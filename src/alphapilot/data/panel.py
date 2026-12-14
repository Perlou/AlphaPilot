"""截面面板 FactorPanel、从数据湖组装与 PanelDataSource 适配器。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from typing import Any

import numpy as np
import pandas as pd

from alphapilot.data.lake import Lake
from alphapilot.data.quality import QualityReport, panel_quality_report
from alphapilot.data.snapshot import SnapshotManifest
from alphapilot.data.universe import BENCH_CODES, FACTOR_END_DEFAULT, FACTOR_START_DEFAULT, report_deadline
from alphapilot.quant.rules.board import board_rule
from alphapilot.quant.rules.tradability import tradable_status

DAILY_FIELDS: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "adj_factor",
    "volume",
    "amount",
    "float_shares",
    "total_shares",
)


def _board_cn_name(code: str) -> str:
    return board_rule(code).name


@dataclass
class FactorPanel:
    """日频宽表面板（满足 quant.contracts.FactorPanelLike 协议，与 qtc FactorPanel 数值口径一致）。"""

    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    adj_factor: pd.DataFrame
    volume: pd.DataFrame
    amount: pd.DataFrame
    float_shares: pd.DataFrame
    total_shares: pd.DataFrame
    info: pd.DataFrame
    fin: pd.DataFrame
    bench: pd.DataFrame
    is_synthetic: bool = False
    notes: list[str] = field(default_factory=list)
    snapshot_id: str | None = None
    alt_fields: dict[str, pd.DataFrame] = field(default_factory=dict)

    @property
    def dates(self) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(self.close.index)

    @property
    def codes(self) -> pd.Index:
        return self.close.columns

    @cached_property
    def adj_close(self) -> pd.DataFrame:
        return self.close * self.adj_factor

    @cached_property
    def adj_open(self) -> pd.DataFrame:
        return self.open * self.adj_factor

    @cached_property
    def close_ffill(self) -> pd.DataFrame:
        return self.close.ffill()

    @cached_property
    def mcap(self) -> pd.DataFrame:
        return self.close_ffill * self.float_shares

    @cached_property
    def total_mcap(self) -> pd.DataFrame:
        return self.close_ffill * self.total_shares

    @cached_property
    def turnover(self) -> pd.DataFrame:
        return self.volume / self.float_shares

    @cached_property
    def daily_ret(self) -> pd.DataFrame:
        r = self.adj_close.ffill().pct_change(fill_method=None)
        return r.where(self.close.notna())

    def bench_ret(self, name: str = "hs300") -> pd.Series:
        return self.bench[f"{name}_close"].pct_change(fill_method=None)


def build_panel(  # noqa: PLR0912, PLR0915
    lake: Lake,
    *,
    universe_id: str = "course_panel_v1",
    start: date | str | None = None,
    end: date | str | None = None,
    manifest: SnapshotManifest | None = None,
    bench_codes: Mapping[str, str] = BENCH_CODES,
) -> FactorPanel:
    """从数据湖（或指定不可变快照）组装 FactorPanel 宽表。"""
    instruments = lake.read_meta("instruments", manifest=manifest)
    universe_df = lake.read_universe(universe_id, manifest=manifest)

    if instruments is not None and not instruments.empty:
        info = instruments.copy()
        idx_col = "symbol" if "symbol" in info.columns else "code"
        info[idx_col] = info[idx_col].astype(str)
        info = info.drop_duplicates(idx_col, keep="last").set_index(idx_col)
        info.index.name = "code"
        if universe_df is not None and not universe_df.empty:
            u_col = "symbol" if "symbol" in universe_df.columns else "code"
            u_syms = sorted(universe_df[u_col].astype(str).unique().tolist())
            info = info.reindex(u_syms)
    elif universe_df is not None and not universe_df.empty:
        info = universe_df.copy()
        u_col = "symbol" if "symbol" in info.columns else "code"
        info[u_col] = info[u_col].astype(str)
        info = info.drop_duplicates(u_col, keep="last").set_index(u_col)
        info.index.name = "code"
    else:
        syms = lake.symbols("daily/", manifest=manifest)
        if not syms:
            raise ValueError(f"数据湖中未找到股票池 {universe_id!r} 或任何日线数据")
        info = pd.DataFrame({"name": syms, "sector": "未知", "industry": "未知"}, index=pd.Index(syms, name="code"))

    info = info.sort_index()
    info["board"] = [_board_cn_name(str(c)) for c in info.index]
    if "list_date" in info.columns:
        info["list_date"] = pd.to_datetime(info["list_date"])
    else:
        info["list_date"] = pd.Timestamp("2015-01-05")

    symbols = info.index.astype(str).tolist()
    daily_long = lake.read_daily(symbols=symbols, start=start, end=end, manifest=manifest)
    if daily_long.empty:
        raise ValueError(f"股票池 {universe_id!r} 在区间 [{start}, {end}] 内无日线数据")

    # 基准指数与交易日历（默认取沪深 300 交易日，缺失时回退日线并集）
    bench_frames: dict[str, pd.Series] = {}
    calendar: pd.DatetimeIndex | None = None
    for bname, bcode in bench_codes.items():
        bdf = lake.read_index(codes=[bcode], start=start, end=end, manifest=manifest)
        if bdf.empty:
            continue
        bdf = bdf.set_index("trade_date").sort_index()
        bench_frames[f"{bname}_open"] = bdf["open"].astype(float)
        bench_frames[f"{bname}_close"] = bdf["close"].astype(float)
        if bname == "hs300":
            calendar = pd.DatetimeIndex(bdf.index)

    if calendar is None or len(calendar) == 0:
        calendar = pd.DatetimeIndex(sorted(daily_long["trade_date"].unique()))
    calendar.name = "date"

    bench = pd.DataFrame(bench_frames, index=calendar)
    bench.index.name = "date"

    # 日线转宽表
    wide: dict[str, pd.DataFrame] = {}
    for col in ("open", "high", "low", "close", "volume", "amount"):
        w = (
            daily_long.pivot(index="trade_date", columns="symbol", values=col)
            .reindex(index=calendar, columns=info.index)
            .astype(float)
        )
        w.index.name = "date"
        w.columns.name = None
        wide[col] = w

    # 成交量为 0 或 NaN 视为停牌，价格/成交量/成交额置 NaN
    suspended = wide["volume"].isna() | (wide["volume"] <= 0)
    for col in ("open", "high", "low", "close", "volume", "amount"):
        wide[col] = wide[col].mask(suspended)

    # 后复权因子（阶梯序列对齐交易日历后 ffill，首个除权事件前填 1.0；未上市前保持 NaN）
    started_mask = wide["close"].notna().cummax()
    adj_long = lake.read_adj_factor(symbols=symbols, manifest=manifest)
    if adj_long.empty:
        adj_wide = pd.DataFrame(1.0, index=calendar, columns=info.index, dtype=float)
    else:
        adj_piv = adj_long.pivot(index="trade_date", columns="symbol", values="adj_factor").astype(float)
        union_idx = calendar.union(pd.DatetimeIndex(adj_piv.index)).sort_values()
        adj_wide = adj_piv.reindex(index=union_idx, columns=info.index).ffill().fillna(1.0).reindex(index=calendar)
    adj_wide = adj_wide.where(started_mask)
    adj_wide.index.name = "date"
    adj_wide.columns.name = None
    wide["adj_factor"] = adj_wide

    # 逐日股本（状态量，向前填充）
    shares_long = lake.read_shares(symbols=symbols, manifest=manifest)
    for col in ("float_shares", "total_shares"):
        if shares_long.empty or col not in shares_long.columns:
            sw = pd.DataFrame(np.nan, index=calendar, columns=info.index, dtype=float)
        else:
            spiv = shares_long.pivot(index="trade_date", columns="symbol", values=col).astype(float)
            union_idx = calendar.union(pd.DatetimeIndex(spiv.index)).sort_values()
            sw = spiv.reindex(index=union_idx, columns=info.index).ffill().reindex(index=calendar)
        sw.index.name = "date"
        sw.columns.name = None
        wide[col] = sw

    # 财报长表
    fin = lake.read_meta("fin/all", manifest=manifest)
    if fin is None or fin.empty:
        fin = pd.DataFrame(
            columns=[
                "code",
                "end_date",
                "ann_date",
                "ann_source",
                "latest_ann_date",
                "net_profit",
                "revenue",
                "eps",
                "bvps",
                "roe",
                "total_shares_end",
                "equity",
            ]
        )
    else:
        fin = fin.copy()
        if "symbol" in fin.columns and "code" not in fin.columns:
            fin = fin.rename(columns={"symbol": "code"})
        fin["code"] = fin["code"].astype(str)
        fin = fin[fin["code"].isin(symbols)].reset_index(drop=True)
        for dcol in ("end_date", "ann_date", "latest_ann_date"):
            if dcol in fin.columns:
                fin[dcol] = pd.to_datetime(fin[dcol], errors="coerce")
        if "ann_date" in fin.columns and fin["ann_date"].isna().any():
            miss = fin["ann_date"].isna()
            fin.loc[miss, "ann_date"] = report_deadline(fin.loc[miss, "end_date"]).to_numpy()
            if "ann_source" in fin.columns:
                fin.loc[miss, "ann_source"] = "截止日补齐"

    return FactorPanel(
        open=wide["open"],
        high=wide["high"],
        low=wide["low"],
        close=wide["close"],
        adj_factor=wide["adj_factor"],
        volume=wide["volume"],
        amount=wide["amount"],
        float_shares=wide["float_shares"],
        total_shares=wide["total_shares"],
        info=info,
        fin=fin,
        bench=bench,
        is_synthetic=bool(manifest.is_synthetic) if manifest is not None else False,
        snapshot_id=manifest.snapshot_id if manifest is not None else None,
    )


def load_course_panel(lake: Lake, manifest: SnapshotManifest | None = None) -> FactorPanel:
    """加载导入的课程面板 course_panel_v1（对应 qtc _load_cached 语义）。"""
    return build_panel(lake, universe_id="course_panel_v1", manifest=manifest)


def _month_ends(calendar: pd.DatetimeIndex) -> pd.DatetimeIndex:
    s = pd.Series(calendar, index=calendar)
    return pd.DatetimeIndex(s.groupby(calendar.to_period("M")).last().to_numpy())


class PanelDataSource:
    """实现 quant.contracts.DataSource 的面板薄适配器（迁移自 mini_quant PanelDataSource）。"""

    def __init__(self, panel: FactorPanel) -> None:
        self.panel = panel
        self.as_of: pd.Timestamp | None = None
        self._cache: dict[Any, Any] = {}

    def update(self, end: str) -> pd.Timestamp:
        cal = self.calendar
        avail = cal[cal <= pd.Timestamp(end)]
        if len(avail) == 0:
            raise ValueError(f"{end} 之前没有任何数据")
        self.as_of = pd.Timestamp(avail[-1])
        return self.as_of

    def load_prices(self, start: str, end: str) -> pd.DataFrame:
        return self.panel.close.loc[pd.Timestamp(start) : pd.Timestamp(end)]

    @property
    def is_synthetic(self) -> bool:
        return bool(self.panel.is_synthetic)

    @property
    def calendar(self) -> pd.DatetimeIndex:
        return self.panel.dates

    @property
    def codes(self) -> pd.Index:
        return self.panel.codes

    @property
    def info(self) -> pd.DataFrame:
        return self.panel.info

    @property
    def sector(self) -> pd.Series:
        return self.panel.info["sector"]

    def label(self) -> str:
        return "合成数据（仅用于跑通流程，不代表真实市场）" if self.is_synthetic else "真实数据"

    def _cached(self, key: Any, fn: Callable[[], Any]) -> Any:
        if key not in self._cache:
            self._cache[key] = fn()
        return self._cache[key]

    def rebalance_dates(
        self,
        start: str | None = None,
        end: str | None = None,
    ) -> pd.DatetimeIndex:
        s = start or FACTOR_START_DEFAULT
        e = end or FACTOR_END_DEFAULT

        def _compute() -> pd.DatetimeIndex:
            me = _month_ends(self.calendar)
            return me[(me >= pd.Timestamp(s)) & (me <= pd.Timestamp(e))]

        return self._cached(("rebal", s, e), _compute)

    def tradable(self, dates: pd.DatetimeIndex) -> dict[str, pd.DataFrame]:
        return self._cached(("tradable", tuple(dates)), lambda: tradable_status(self.panel, dates))

    def sellable(self, dates: pd.DatetimeIndex) -> pd.DataFrame:
        return self.tradable(dates)["trading"]

    def _next_rebalance(self, dates: pd.DatetimeIndex) -> pd.DatetimeIndex:
        me = _month_ends(self.calendar)
        nxt: list[Any] = list(dates[1:])
        later = me[me > dates[-1]]
        nxt.append(later[0] if len(later) else pd.NaT)
        return pd.DatetimeIndex(nxt)

    def _loc_int(self, cal: pd.DatetimeIndex, dt: Any) -> int:
        loc = cal.get_loc(pd.Timestamp(dt))
        if not isinstance(loc, (int, np.integer)):
            raise KeyError(f"日期在交易日历中不唯一：{dt}")
        return int(loc)

    def period_returns(self, dates: pd.DatetimeIndex) -> pd.DataFrame:
        def _compute() -> pd.DataFrame:
            cal = self.calendar
            px = self.panel.adj_open.fillna(self.panel.adj_close.ffill())
            entry = cal.get_indexer(dates) + 1
            nxt = self._next_rebalance(dates)
            exit_idx = np.array(
                [self._loc_int(cal, d) + 1 if pd.notna(d) and self._loc_int(cal, d) + 1 < len(cal) else -1 for d in nxt]
            )
            out = pd.DataFrame(np.nan, index=dates, columns=self.codes)
            ok = (entry < len(cal)) & (exit_idx > 0)
            out.loc[dates[ok]] = px.iloc[exit_idx[ok]].to_numpy() / px.iloc[entry[ok]].to_numpy() - 1.0
            return out

        return self._cached(("pret", tuple(dates)), _compute)

    def bench_returns(self, dates: pd.DatetimeIndex, name: str = "hs300") -> pd.Series:
        def _compute() -> pd.Series:
            cal = self.calendar
            o = self.panel.bench[f"{name}_open"]
            entry = cal.get_indexer(dates) + 1
            nxt = self._next_rebalance(dates)
            vals: list[float] = []
            for i, d in zip(entry, nxt, strict=True):
                if pd.isna(d) or i >= len(cal):
                    vals.append(float("nan"))
                    continue
                pos = self._loc_int(cal, d) + 1
                if pos >= len(cal):
                    vals.append(float("nan"))
                else:
                    vals.append(float(o.iloc[pos] / o.iloc[i] - 1.0))
            return pd.Series(vals, index=dates, name=name)

        return self._cached(("bench", name, tuple(dates)), _compute)

    def ew_universe_returns(self, dates: pd.DatetimeIndex) -> pd.Series:
        ret = self.period_returns(dates)
        mask = self.tradable(dates)["all"]
        return ret.where(mask).mean(axis=1).rename("ew_universe")

    def price_at(self, dt: Any) -> pd.Series:
        return self.panel.close_ffill.loc[pd.Timestamp(dt)]

    def next_trading_day(self, dt: Any) -> pd.Timestamp:
        cal = self.calendar
        i = self._loc_int(cal, dt)
        if i + 1 >= len(cal):
            raise ValueError(f"{dt} 之后没有交易日数据")
        return pd.Timestamp(cal[i + 1])

    def adv_amount(self, dt: Any, window: int = 20) -> pd.Series:
        amt = self.panel.amount.loc[: pd.Timestamp(dt)].tail(window)
        return amt.mean()

    def daily_vol(self, dt: Any, window: int = 60) -> pd.Series:
        r = self.panel.daily_ret.loc[: pd.Timestamp(dt)].tail(window)
        return r.std()

    @cached_property
    def log_mcap(self) -> pd.DataFrame:
        return pd.DataFrame(np.log(self.panel.mcap), index=self.panel.mcap.index, columns=self.panel.mcap.columns)

    def quality_report(self, start: date | str | None = None, end: date | str | None = None) -> QualityReport:
        return panel_quality_report(self.panel, start=start, end=end)

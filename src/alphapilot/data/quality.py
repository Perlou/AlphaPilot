"""数据质量检查与报告（迁移自 phase-01 quality.py 与 mini_quant panel_source.quality_report）。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from alphapilot.core.markdown import write_markdown
from alphapilot.quant.rules.board import board_rule

if TYPE_CHECKING:
    from alphapilot.data.panel import FactorPanel

ISSUE_COLUMNS: list[str] = ["symbol", "date", "check", "detail"]


@dataclass(frozen=True)
class QualityItem:
    """单项面板质量检查结果。"""

    check: str
    value: float | int
    threshold: str
    passed: bool
    detail: str = ""


@dataclass
class QualityReport:
    """结构化数据质量报告（支持 JSON 摘要与 Markdown 渲染）。"""

    items: list[QualityItem]
    issues: pd.DataFrame

    @property
    def passed(self) -> bool:
        return all(item.passed for item in self.items) and self.issues.empty

    def summary(self) -> dict[str, Any]:
        counts = self.issues["check"].value_counts().to_dict() if not self.issues.empty else {}
        return {
            "passed": self.passed,
            "issue_count": len(self.issues),
            "issue_counts": {str(k): int(v) for k, v in counts.items()},
            "items": [
                {
                    "check": it.check,
                    "value": it.value,
                    "threshold": it.threshold,
                    "passed": it.passed,
                    "detail": it.detail,
                }
                for it in self.items
            ],
        }

    def to_markdown(self) -> str:
        lines = ["# 数据质量报告", ""]
        if self.items:
            lines.append("| 检查项 | 数值 | 阈值 | 结论 |")
            lines.append("|---|---:|---|---|")
            for it in self.items:
                verdict = "✅" if it.passed else "⚠️ 需排查"
                lines.append(f"| {it.check} | {it.value} | {it.threshold} | {verdict} |")
            lines.append("")
        if self.issues.empty:
            lines.append("未发现数据质量问题。")
        else:
            lines.append(f"共发现 {len(self.issues)} 条明细问题：")
            lines.append("")
            summary_df = summarize(self.issues)
            lines.append("| 检查项 | 条数 |")
            lines.append("|---|---:|")
            for check_name, cnt in summary_df.items():
                lines.append(f"| {check_name} | {cnt} |")
        return "\n".join(lines) + "\n"


def _date_col(df: pd.DataFrame) -> str:
    if "trade_date" in df.columns:
        return "trade_date"
    if "date" in df.columns:
        return "date"
    raise KeyError("输入表缺少 trade_date 或 date 列")


def check_quality(  # noqa: PLR0912, PLR0915
    df_long: pd.DataFrame,
    *,
    adj_factor: pd.DataFrame | None = None,
    calendar: pd.DatetimeIndex | None = None,
    limit_tolerance: float = 0.005,
    max_gap_days: int = 10,
) -> pd.DataFrame:
    """长表日线质量检查（迁移自 phase-01 quality.py，统一使用 quant.rules.board.board_rule）。

    检查项（英文 check code）：
    - duplicate_key: (symbol, date) 重复
    - missing_price: OHLC 存在缺失
    - non_positive_price: OHLC <= 0
    - negative_volume: volume < 0
    - ohlc_invalid: high < low 或 high < max(open, close) 或 low > min(open, close)
    - limit_breach: 非除权日单日涨跌幅超过板块涨跌幅 + limit_tolerance
    - adj_jump: 复权因子单日跳变超过 50%
    - gap: 交易日缺失间隔超过 max_gap_days（提供 calendar 时按交易日历，否则按自然日）
    """
    if df_long.empty:
        return pd.DataFrame(columns=ISSUE_COLUMNS)

    dcol = _date_col(df_long)
    df = df_long.copy()
    df[dcol] = pd.to_datetime(df[dcol])
    df["symbol"] = df["symbol"].astype(str)

    records: list[dict[str, Any]] = []

    def _add(sym: str, dt: Any, check: str, detail: str) -> None:
        records.append({"symbol": sym, "date": pd.Timestamp(dt), "check": check, "detail": detail})

    # 1. 重复主键
    dups = df[df.duplicated(subset=["symbol", dcol], keep=False)]
    for sym, dt in dups[["symbol", dcol]].drop_duplicates().itertuples(index=False):
        _add(str(sym), dt, "duplicate_key", "重复的 (symbol, date) 记录")

    df = df.drop_duplicates(subset=["symbol", dcol], keep="last").sort_values(["symbol", dcol])

    # 2. 缺失价格
    ohlc_cols = [c for c in ("open", "high", "low", "close") if c in df.columns]
    if ohlc_cols:
        missing = df[df[ohlc_cols].isna().any(axis=1)]
        for row in missing.itertuples(index=False):
            _add(str(row.symbol), getattr(row, dcol), "missing_price", "OHLC 存在 NaN")

        # 3. 非正价格
        non_pos = df[(df[ohlc_cols] <= 0).any(axis=1)]
        for row in non_pos.itertuples(index=False):
            _add(str(row.symbol), getattr(row, dcol), "non_positive_price", "OHLC 存在 <= 0")

    # 4. 负成交量
    if "volume" in df.columns:
        neg_vol = df[df["volume"] < 0]
        for row in neg_vol.itertuples(index=False):
            _add(str(row.symbol), getattr(row, dcol), "negative_volume", f"volume={row.volume}")

    # 5. OHLC 逻辑关系
    if {"open", "high", "low", "close"}.issubset(df.columns):
        invalid_ohlc = df[
            (df["high"] < df["low"])
            | (df["high"] < df[["open", "close"]].max(axis=1) - 1e-8)
            | (df["low"] > df[["open", "close"]].min(axis=1) + 1e-8)
        ]
        for row in invalid_ohlc.itertuples(index=False):
            _add(
                str(row.symbol),
                getattr(row, dcol),
                "ohlc_invalid",
                f"O={row.open}, H={row.high}, L={row.low}, C={row.close}",
            )

    # 预构建除权日映射
    ex_days_by_sym: dict[str, set[pd.Timestamp]] = {}
    if adj_factor is not None and not adj_factor.empty:
        af = adj_factor.copy()
        af_dcol = _date_col(af)
        af[af_dcol] = pd.to_datetime(af[af_dcol])
        af["symbol"] = af["symbol"].astype(str)
        for sym, grp in af.sort_values(af_dcol).groupby("symbol"):
            fac = grp["adj_factor"].astype(float)
            ratio = fac / fac.shift(1)
            changed = fac.ne(fac.shift(1)) & fac.shift(1).notna()
            ex_days_by_sym[str(sym)] = set(grp.loc[changed, af_dcol])
            jumps = grp[(ratio > 1.5) | (ratio < 0.5)]
            for row in jumps.itertuples(index=False):
                _add(str(sym), getattr(row, af_dcol), "adj_jump", f"adj_factor={row.adj_factor}")

    # 6. 超涨跌幅（按个股与日期调用 quant.rules.board.board_rule）与缺口
    cal_arr = pd.DatetimeIndex(sorted(calendar)) if calendar is not None and len(calendar) > 0 else None
    for sym, grp in df.groupby("symbol", sort=True):
        sym_str = str(sym)
        g = grp.sort_values(dcol).reset_index(drop=True)
        ex_days = ex_days_by_sym.get(sym_str, set())
        if "close" in g.columns and len(g) >= 2:
            ret = g["close"].astype(float).pct_change(fill_method=None)
            for idx in range(1, len(g)):
                r = float(ret.iloc[idx])
                if not np.isfinite(r):
                    continue
                dt_val = g[dcol].iloc[idx]
                dt = pd.Timestamp(str(dt_val))
                if dt in ex_days:
                    continue
                lim = board_rule(sym_str, trade_date=dt.date()).limit_pct
                if abs(r) > lim + limit_tolerance:
                    _add(sym_str, dt, "limit_breach", f"ret={r:.4f} > limit={lim:.2%}")

        # 缺口检查
        dates = pd.DatetimeIndex(g[dcol])
        if cal_arr is not None:
            sub_cal = cal_arr[(cal_arr >= dates[0]) & (cal_arr <= dates[-1])]
            missing_dates = sub_cal.difference(dates)
            if len(missing_dates) > max_gap_days:
                _add(sym_str, missing_dates[0], "gap", f"相对交易日历缺失 {len(missing_dates)} 个交易日")
        elif len(dates) >= 2:
            gaps = dates.to_series().diff().dt.days
            for dt, gap_days in gaps[gaps > max_gap_days].items():
                _add(sym_str, dt, "gap", f"相邻记录间隔 {int(gap_days)} 自然日")

    if not records:
        return pd.DataFrame(columns=ISSUE_COLUMNS)
    return pd.DataFrame(records, columns=ISSUE_COLUMNS).sort_values(["symbol", "date", "check"]).reset_index(drop=True)


def summarize(issues: pd.DataFrame) -> pd.Series:
    """按 check 汇总问题条数。"""
    if issues.empty:
        return pd.Series(dtype="int64", name="count")
    return issues["check"].value_counts().rename("count")


def write_report(report: QualityReport, out_dir: Path, *, stem: str = "quality_report") -> tuple[Path, Path]:
    """将质量报告同时落盘为 Markdown 与 JSON。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = write_markdown(out_dir / f"{stem}.md", report.to_markdown())
    json_path = out_dir / f"{stem}.json"
    json_path.write_text(json.dumps(report.summary(), indent=2, ensure_ascii=False), encoding="utf-8")
    return md_path, json_path


def panel_quality_report(
    panel: FactorPanel,
    *,
    start: date | str | None = None,
    end: date | str | None = None,
) -> QualityReport:
    """宽表面板质量检查（迁移自 mini_quant PanelDataSource.quality_report，英文 check code）。"""
    sl = slice(pd.Timestamp(start) if start else None, pd.Timestamp(end) if end else None)
    close = panel.close.loc[sl]
    vol = panel.volume.loc[sl]
    high = panel.high.loc[sl]
    low = panel.low.loc[sl]
    adj = panel.adj_factor.loc[sl]

    list_dates = pd.to_datetime(panel.info["list_date"]).reindex(close.columns).to_numpy()
    listed = pd.DataFrame(
        close.index.to_numpy()[:, None] >= (list_dates[None, :] + np.timedelta64(30, "D")),
        index=close.index,
        columns=close.columns,
    )
    listed_total = max(int(listed.to_numpy().sum()), 1)
    missing_rate = float((close.isna() & listed).to_numpy().sum()) / listed_total
    zero_vol = int(((vol == 0) & close.notna()).to_numpy().sum())

    limits = pd.Series({c: board_rule(str(c)).limit_pct for c in close.columns})
    raw_ret = close / close.ffill().shift(1) - 1.0
    ex_day = adj.ne(adj.shift(1))
    jumps = int(((raw_ret.abs() > limits + 0.005) & ~ex_day & close.notna()).to_numpy().sum())
    bad_px = int(((close <= 0) | (high < low)).to_numpy().sum())
    dup_dates = int(close.index.duplicated().sum())
    n_valid = max(int(close.notna().to_numpy().sum()), 1)

    items = [
        QualityItem("post_listing_missing_rate", round(missing_rate, 6), "< 0.05", missing_rate < 0.05),
        QualityItem("duplicate_dates", dup_dates, "== 0", dup_dates == 0),
        QualityItem("invalid_prices", bad_px, "== 0", bad_px == 0),
        QualityItem("zero_volume_with_price", zero_vol, "== 0", zero_vol == 0),
        QualityItem("non_ex_limit_jumps", jumps, "<= 0.01% samples", jumps <= 1e-4 * n_valid),
    ]
    return QualityReport(items=items, issues=pd.DataFrame(columns=ISSUE_COLUMNS))

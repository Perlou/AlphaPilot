"""数据湖刷新与沪深 300 股票池拉取（ROADMAP M6、quant-core.md §4.7、spec §8.7）。

设计约束（R2）：本模块位于 alphapilot.data，绝不接触数据库或 LLM。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from alphapilot.core.clock import CN_TZ
from alphapilot.data.lake import Lake
from alphapilot.data.quality import check_quality
from alphapilot.data.snapshot import (
    KnownBias,
    SnapshotManifest,
    create_snapshot,
    default_biases,
    verify_snapshot,
)
from alphapilot.data.sources.base import (
    AdjFactorSource,
    DailyBarSource,
    IndexSource,
    UniverseSource,
)
from alphapilot.data.universe import BENCH_CODES, INDUSTRY_TO_SECTOR, UniverseSpec, load_universe_specs

_BLOCKING_CHECKS = frozenset({"non_positive_price", "negative_volume", "ohlc_invalid"})


@dataclass
class RefreshReport:
    """一次数据湖刷新的结构化结果。"""

    universe_id: str
    as_of: date
    symbols_requested: int
    symbols_updated: int
    symbols_failed: list[str] = field(default_factory=list)
    benchmarks_updated: list[str] = field(default_factory=list)
    quality_issue_count: int = 0
    snapshot_id: str | None = None
    snapshot_manifest: SnapshotManifest | None = None
    verify_errors: list[str] = field(default_factory=list)
    known_biases: list[KnownBias] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "universe_id": self.universe_id,
            "as_of": self.as_of.isoformat(),
            "symbols_requested": self.symbols_requested,
            "symbols_updated": self.symbols_updated,
            "symbols_failed": list(self.symbols_failed),
            "benchmarks_updated": list(self.benchmarks_updated),
            "quality_issue_count": self.quality_issue_count,
            "snapshot_id": self.snapshot_id,
            "verify_errors": list(self.verify_errors),
            "known_biases": [b.to_dict() for b in self.known_biases],
            "content_hash": self.snapshot_manifest.content_hash if self.snapshot_manifest else None,
            "date_min": self.snapshot_manifest.date_min.isoformat() if self.snapshot_manifest else None,
            "date_max": self.snapshot_manifest.date_max.isoformat() if self.snapshot_manifest else None,
            "n_symbols": self.snapshot_manifest.n_symbols if self.snapshot_manifest else 0,
        }


def _normalize_constituent_codes(cons_df: pd.DataFrame) -> pd.DataFrame:
    """将不同数据源返回的成分股 DataFrame 规范化为含 code/name/industry/sector 列。"""
    if cons_df.empty:
        return pd.DataFrame(columns=["code", "name", "industry", "sector"])
    df = cons_df.copy()
    code_col = next((c for c in ("code", "symbol", "成分券代码", "品种代码", "股票代码") if c in df.columns), None)
    if code_col is None:
        raise ValueError(f"成分股数据缺少代码列：{list(df.columns)}")
    df["code"] = df[code_col].astype(str).str.extract(r"(\d{6})", expand=False)
    df = df[df["code"].notna()].drop_duplicates("code")
    name_col = next((c for c in ("name", "成分券名称", "品种名称", "股票名称") if c in df.columns), None)
    df["name"] = df[name_col].astype(str) if name_col else df["code"]
    ind_col = next((c for c in ("industry", "所处行业") if c in df.columns), None)
    df["industry"] = df[ind_col].astype(str) if ind_col else "未知"
    if "sector" not in df.columns:
        df["sector"] = df["industry"].map(INDUSTRY_TO_SECTOR).fillna("其他")
    return df[["code", "name", "industry", "sector"]].sort_values("code").reset_index(drop=True)


def refresh_lake(  # noqa: PLR0912, PLR0915
    lake: Lake,
    *,
    universe_id: str = "hs300_current",
    universe_config_path: Path = Path("configs/universe.yaml"),
    end_date: date | None = None,
    daily_source: DailyBarSource | None = None,
    adj_source: AdjFactorSource | None = None,
    index_source: IndexSource | None = None,
    universe_source: UniverseSource | None = None,
    symbols_override: Sequence[str] | None = None,
    create_snap: bool = True,
    max_symbols: int | None = None,
) -> RefreshReport:
    """刷新指定股票池到最新交易日，写入 CAS Parquet 数据湖并生成不可变快照。

    - 若未显式传入数据源，默认构造 EastMoney + Sina 的 FallbackDailySource（受 AP_OFFLINE=1 严格约束）。
    - `hs300_current` 自动附带 `default_biases("hs300_current", ...)` 幸存者偏差/静态行业/停牌披露。
    """
    _, specs = load_universe_specs(universe_config_path)
    if universe_id not in specs:
        raise KeyError(f"未在 {universe_config_path} 中找到股票池：{universe_id}")
    spec: UniverseSpec = specs[universe_id]
    eff_end = end_date or spec.price_end or datetime.now(CN_TZ).date()

    if daily_source is None or adj_source is None or index_source is None or universe_source is None:
        from alphapilot.data.sources.eastmoney import EastmoneySource
        from alphapilot.data.sources.fallback import SyntheticPolicy, fetch_with_fallback
        from alphapilot.data.sources.sina import SinaSource

        em = EastmoneySource()
        sina = SinaSource()

        class _FallbackDailyAdapter:
            name = "eastmoney+sina"

            def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
                res = fetch_with_fallback(
                    [
                        ("eastmoney", lambda: em.fetch_daily(symbol, start, end)),
                        ("sina", lambda: sina.fetch_daily(symbol, start, end)),
                    ],
                    None,
                    label=f"daily:{symbol}",
                    policy=SyntheticPolicy.NEVER,
                )
                return res.frame

        if daily_source is None:
            daily_source = _FallbackDailyAdapter()
        if adj_source is None:
            adj_source = sina
        if index_source is None:
            index_source = em
        if universe_source is None:
            universe_source = em

    # 1. 确定目标标的列表
    if symbols_override is not None:
        target_symbols = sorted({str(s).strip() for s in symbols_override if str(s).strip()})
        info_df = pd.DataFrame({"code": target_symbols, "name": target_symbols, "industry": "未知", "sector": "其他"})
    elif spec.kind == "index_current":
        assert universe_source is not None  # noqa: S101
        idx_code = spec.index_code or "000300"
        raw_cons = universe_source.fetch_constituents(idx_code)
        info_df = _normalize_constituent_codes(raw_cons)
        target_symbols = info_df["code"].tolist()
    else:
        target_symbols = sorted(lake.symbols("daily/"))
        info_df = pd.DataFrame({"code": target_symbols, "name": target_symbols, "industry": "未知", "sector": "其他"})

    if max_symbols is not None and max_symbols > 0:
        target_symbols = target_symbols[:max_symbols]
        info_df = info_df[info_df["code"].isin(target_symbols)].reset_index(drop=True)

    # 2. 增量拉取每只股票日线 + 后复权因子并批量写入 CAS 数据湖
    updated = 0
    failed: list[str] = []
    issue_count = 0
    src_name = getattr(daily_source, "name", "refresh")

    with lake.batch():
        for sym in target_symbols:
            try:
                last_ts = lake.last_date(sym)
                fetch_start = (
                    max(spec.price_start, last_ts.date() - timedelta(days=5))
                    if last_ts is not None
                    else spec.price_start
                )
                bars = daily_source.fetch_daily(sym, fetch_start, eff_end)
                if bars is not None and not bars.empty:
                    df_chk = bars.copy()
                    if "symbol" not in df_chk.columns:
                        df_chk["symbol"] = sym
                    issues = check_quality(df_chk)
                    issue_count += len(issues)
                    if not issues.empty and bool(issues["check"].isin(_BLOCKING_CHECKS).any()):
                        failed.append(sym)
                        continue
                    lake.write_daily(sym, df_chk, source=str(src_name))

                try:
                    adj = adj_source.fetch_adj_factor(sym)
                    if adj is not None and not adj.empty:
                        lake.write_adj_factor(sym, adj)
                except Exception:  # noqa: S110
                    pass

                updated += 1
            except Exception:
                failed.append(sym)

        if not info_df.empty:
            lake.write_universe(universe_id, info_df)
            lake.write_meta("universe_info", info_df)

        benchmarks_updated: list[str] = []
        for bench_name, bench_code in BENCH_CODES.items():
            try:
                idx_df = index_source.fetch_index(bench_code, spec.price_start, eff_end)
                if idx_df is not None and not idx_df.empty:
                    lake.write_index(bench_code, idx_df, source=str(getattr(index_source, "name", "index")))
                    benchmarks_updated.append(bench_name)
            except Exception:  # noqa: S112
                continue

    n_syms = len(lake.symbols("daily/"))
    biases = default_biases(universe_id, is_synthetic=False, date_max=eff_end, n_symbols=max(1, n_syms))

    report = RefreshReport(
        universe_id=universe_id,
        as_of=eff_end,
        symbols_requested=len(target_symbols),
        symbols_updated=updated,
        symbols_failed=failed,
        benchmarks_updated=benchmarks_updated,
        quality_issue_count=issue_count,
        known_biases=biases,
    )

    if create_snap and n_syms > 0:
        snap_id, manifest = create_snapshot(
            lake,
            universe_id=universe_id,
            as_of=eff_end,
            is_synthetic=False,
            known_biases=biases,
        )
        report.snapshot_id = snap_id
        report.snapshot_manifest = manifest
        report.verify_errors = verify_snapshot(lake, manifest)

    return report

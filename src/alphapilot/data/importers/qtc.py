"""从 ../qtc/data/cache 导入课程面板与历史行情到 AlphaPilot CAS 数据湖（quant-core.md §4.10）。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from alphapilot.data.lake import Lake
from alphapilot.data.universe import BENCH_CODES

_RE_PANEL = re.compile(r"^factor_panel_(daily|info|fin|bench)\.parquet$")
_RE_ADJ = re.compile(r"^factor_(\d{6})\.parquet$")
_RE_STOCK_RAW = re.compile(r"^stock_(\d{6})_none_(\d{8})_(\d{8})\.parquet$")
_RE_STOCK_EM_ADJ = re.compile(r"^stock_(\d{6})_(qfq|hfq)_.*\.parquet$")
_RE_INDEX = re.compile(r"^index_(\d{6})_none_.*\.parquet$")
_RE_ETF = re.compile(r"^etf_(\d{6})_(none|hfq)_.*\.parquet$")


@dataclass
class ImportReport:
    """qtc 缓存导入报告。"""

    symbols: int = 0
    files_read: int = 0
    objects_written: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "symbols": self.symbols,
            "files_read": self.files_read,
            "objects_written": self.objects_written,
            "skipped_count": len(self.skipped),
            "warnings": list(self.warnings),
        }


def _import_factor_panel(src: Path, lake: Lake, report: ImportReport) -> set[str]:  # noqa: PLR0915
    panel_daily = src / "factor_panel_daily.parquet"
    panel_info = src / "factor_panel_info.parquet"
    panel_fin = src / "factor_panel_fin.parquet"
    panel_bench = src / "factor_panel_bench.parquet"
    if not all(p.exists() for p in (panel_daily, panel_info, panel_fin, panel_bench)):
        report.warnings.append("未找到完整的 factor_panel_*.parquet，跳过课程面板导入")
        return set()

    daily = pd.read_parquet(panel_daily)
    info = pd.read_parquet(panel_info)
    fin = pd.read_parquet(panel_fin)
    bench = pd.read_parquet(panel_bench)
    report.files_read += 4

    # 1. instruments 与 universe/course_panel_v1
    info_df = info.copy()
    if info_df.index.name == "code" or "code" not in info_df.columns:
        info_df = info_df.reset_index()
    if "code" in info_df.columns and "symbol" not in info_df.columns:
        info_df = info_df.rename(columns={"code": "symbol"})
    info_df["symbol"] = info_df["symbol"].astype(str)
    report.objects_written += lake.write_meta("instruments", info_df).objects_created
    report.objects_written += lake.write_universe("course_panel_v1", info_df).objects_created

    # 2. 财报长表
    fin_df = fin.copy()
    if "code" in fin_df.columns:
        fin_df["code"] = fin_df["code"].astype(str)
    report.objects_written += lake.write_meta("fin/all", fin_df).objects_created

    # 3. 基准指数与交易日历
    calendar_df = pd.DataFrame({"trade_date": pd.to_datetime(bench.index).date})
    report.objects_written += lake.write_meta("trade_calendar", calendar_df).objects_created
    for bname, bcode in BENCH_CODES.items():
        ocol, ccol = f"{bname}_open", f"{bname}_close"
        if ocol in bench.columns and ccol in bench.columns:
            bdf = pd.DataFrame(
                {
                    "trade_date": bench.index,
                    "open": bench[ocol].astype(float),
                    "high": bench[[ocol, ccol]].max(axis=1).astype(float),
                    "low": bench[[ocol, ccol]].min(axis=1).astype(float),
                    "close": bench[ccol].astype(float),
                    "volume": float("nan"),
                    "amount": float("nan"),
                }
            )
            report.objects_written += lake.write_index(bcode, bdf, source="qtc_panel").objects_created

    # 4. 拆分为 per-symbol 的 daily、adj_factor、shares
    flat = daily.reset_index()
    date_col = "date" if "date" in flat.columns else flat.columns[0]
    code_col = "code" if "code" in flat.columns else flat.columns[1]
    flat[code_col] = flat[code_col].astype(str)
    imported_syms: set[str] = set()
    for sym, grp in flat.groupby(code_col, sort=True):
        sym_str = str(sym)
        imported_syms.add(sym_str)
        bars = grp.rename(columns={date_col: "trade_date"})
        bar_cols = [c for c in ("trade_date", "open", "high", "low", "close", "volume", "amount") if c in bars.columns]
        # 仅写入有有效收盘价的交易日，保持停牌日为缺失
        valid_bars = bars[bar_cols].dropna(subset=["close"])
        if not valid_bars.empty:
            report.objects_written += lake.write_daily(sym_str, valid_bars, source="qtc_panel").objects_created
        if "adj_factor" in bars.columns:
            af = bars[["trade_date", "adj_factor"]].dropna(subset=["adj_factor"]).sort_values("trade_date")
            # 压缩为阶梯变化点以保持与 Sina hfq-factor 相同语义
            if not af.empty:
                changed = af["adj_factor"].ne(af["adj_factor"].shift(1))
                changed.iloc[0] = True
                report.objects_written += lake.write_adj_factor(sym_str, af.loc[changed]).objects_created
        if "total_shares" in bars.columns and "float_shares" in bars.columns:
            sh = bars[["trade_date", "total_shares", "float_shares"]].dropna(subset=["total_shares", "float_shares"])
            if not sh.empty:
                report.objects_written += lake.write_shares(sym_str, sh).objects_created

    return imported_syms


def import_qtc(  # noqa: PLR0912, PLR0915
    src: Path,
    lake: Lake,
    *,
    include: Sequence[str] = ("panel", "stocks", "adj", "index", "etf", "calendar"),
) -> ImportReport:
    """将 qtc 缓存目录导入到 AlphaPilot CAS 数据湖（只读 src，不修改任何 qtc 文件）。"""
    src_path = Path(src)
    if not src_path.exists():
        raise FileNotFoundError(f"qtc 缓存目录不存在：{src_path}")

    inc = set(include)
    report = ImportReport()
    symbols_seen: set[str] = set()

    with lake.batch():
        if "panel" in inc:
            symbols_seen.update(_import_factor_panel(src_path, lake, report))

        for file_path in sorted(src_path.glob("*.parquet")):
            name = file_path.name
            if _RE_PANEL.match(name):
                continue
            if _RE_STOCK_EM_ADJ.match(name):
                report.skipped.append((name, "R1: 跳过东财加减法复权文件"))
                continue

            m_adj = _RE_ADJ.match(name)
            if m_adj and "adj" in inc:
                sym = m_adj.group(1)
                df = pd.read_parquet(file_path)
                report.files_read += 1
                if "adj_factor" not in df.columns and "hfq_factor" in df.columns:
                    df = df.rename(columns={"hfq_factor": "adj_factor"})
                if "adj_factor" in df.columns:
                    report.objects_written += lake.write_adj_factor(sym, df).objects_created
                    symbols_seen.add(sym)
                else:
                    report.skipped.append((name, "缺少 adj_factor 列"))
                continue

            m_stock = _RE_STOCK_RAW.match(name)
            if m_stock and "stocks" in inc:
                sym = m_stock.group(1)
                df = pd.read_parquet(file_path)
                report.files_read += 1
                report.objects_written += lake.write_daily(sym, df, source="qtc_cache").objects_created
                symbols_seen.add(sym)
                continue

            m_idx = _RE_INDEX.match(name)
            if m_idx and "index" in inc:
                code = m_idx.group(1)
                df = pd.read_parquet(file_path)
                report.files_read += 1
                report.objects_written += lake.write_index(code, df, source="qtc_cache").objects_created
                continue

            m_etf = _RE_ETF.match(name)
            if m_etf and "etf" in inc:
                sym, adj_mode = m_etf.group(1), m_etf.group(2)
                df = pd.read_parquet(file_path)
                report.files_read += 1
                variant = "raw" if adj_mode == "none" else "hfq"
                report.objects_written += lake.write_etf(sym, df, source="qtc_cache", variant=variant).objects_created
                continue

            report.skipped.append((name, "未纳入导入范围"))

        # 可选：导入 phase-13 交易日历（若存在）
        if "calendar" in inc:
            cal_csv = src_path.parent / "phase-13" / "trade_calendar.csv"
            if cal_csv.exists():
                cal_df = pd.read_csv(cal_csv)
                report.files_read += 1
                report.objects_written += lake.write_meta("trade_calendar", cal_df).objects_created

    report.symbols = len(symbols_seen)
    return report

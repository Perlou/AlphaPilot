"""复权处理：新浪等比后复权因子挂载（R1/K2）、除权参考价（R7）、ETF 事件日收益修正（R2/K15）。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from alphapilot.data.sources.base import SourceError
from alphapilot.quant.rules.board import round_price


class AdjFactorMissing(SourceError):
    """真实行情缺少新浪后复权因子（K2：禁止静默填 1.0 当作复权价）。"""


def attach_adj_factor(
    bars: pd.DataFrame,
    factor: pd.DataFrame | None,
    *,
    synthetic: bool,
) -> pd.DataFrame:
    """为不复权日线挂载 adj_factor、adj_close、adj_open。

    - R10：synthetic=True 时因子恒为 1.0（合成价格不混用真实复权因子）；
    - K2：synthetic=False 且 factor 为空时抛 AdjFactorMissing；
    - 阶梯序列向 bars 交易日对齐：reindex(union) → ffill → 首个除权事件前填 1.0。
    """
    out = bars.copy()
    if synthetic:
        out["adj_factor"] = 1.0
    else:
        if factor is None or factor.empty or "adj_factor" not in factor.columns:
            raise AdjFactorMissing("真实日线缺少有效的新浪等比后复权因子")
        fac = factor["adj_factor"].astype(float).copy()
        fac.index = pd.to_datetime(fac.index).astype("datetime64[ns]")
        fac = fac[~fac.index.duplicated(keep="last")].sort_index()
        bar_idx = pd.to_datetime(out.index).astype("datetime64[ns]")
        out.index = bar_idx
        union_idx = bar_idx.union(fac.index).sort_values()
        aligned = fac.reindex(union_idx).ffill().fillna(1.0).reindex(bar_idx)
        out["adj_factor"] = aligned.to_numpy(dtype=float)

    out["adj_close"] = out["close"].astype(float) * out["adj_factor"]
    if "open" in out.columns:
        out["adj_open"] = out["open"].astype(float) * out["adj_factor"]
    return out


def add_reference_columns(df: pd.DataFrame) -> pd.DataFrame:
    """计算交易所口径前收盘参考价 pre_close 与除权标志 is_ex_dividend（R7）。

    除权日前收盘参考价 = round_price(close_{t-1} * f_{t-1} / f_t)。
    """
    out = df.copy()
    close = out["close"].astype(float)
    prev_close = close.shift(1)
    if "adj_factor" in out.columns:
        fac = out["adj_factor"].astype(float)
        prev_fac = fac.shift(1)
        is_ex = (fac != prev_fac) & prev_fac.notna() & fac.notna() & (fac > 0)
        raw_ref = np.where(is_ex, prev_close * prev_fac / fac, prev_close)
        out["is_ex_dividend"] = is_ex.fillna(False).astype(bool)
    else:
        raw_ref = prev_close.to_numpy(dtype=float)
        out["is_ex_dividend"] = False

    out["pre_close"] = [round_price(float(x)) if np.isfinite(x) else np.nan for x in raw_ref]
    return out


def etf_corrected_returns(
    raw: pd.Series,
    hfq: pd.Series,
    tol: float = 0.002,
) -> tuple[pd.Series, pd.DataFrame]:
    """ETF 真实总收益（R2 / K15，与 qtc _etf_corrected_returns 口径一致）。

    事件日判定：差值 A = hfq - raw 与比值 M = hfq / raw 当天同时跳变（|dA| > tol 且 |dM| > tol）：
    - 事件后 dA 保持 ≈ 0 → 加减法复权，按现金分红计算：r = P_t / (P_{t-1} - D) - 1；
    - 否则 → 等比复权，直接用 hfq 日收益（拆分、折算、等比分红）。
    """
    raw_s = raw.astype(float)
    hfq_s = hfq.reindex(raw_s.index).astype(float)
    r = raw_s.pct_change(fill_method=None)
    r_hfq = hfq_s.pct_change(fill_method=None)
    d_a = (hfq_s - raw_s).diff()
    d_m = (hfq_s / raw_s).pct_change(fill_method=None)
    is_event = ((d_a.abs() > tol) & (d_m.abs() > tol)).fillna(False).to_numpy()

    rows: list[dict[str, object]] = []
    for i in np.flatnonzero(is_event):
        idx = int(i)
        after = d_a.iloc[idx + 1 : idx + 6]
        additive = len(after) > 0 and bool((after.abs() < 1e-4).all())
        prev = float(raw_s.iloc[idx - 1])
        da_val = float(d_a.iloc[idx])
        if additive and 0.0 < da_val < 0.2 * prev:
            kind = "cash_dividend"
            cash: float = da_val
            fixed = float(raw_s.iloc[idx]) / (prev - cash) - 1.0
        else:
            ratio = prev / float(raw_s.iloc[idx]) * (1.0 + float(r_hfq.iloc[idx]))
            kind = "split" if abs(ratio - 1.0) > 0.05 else "geometric_dividend"
            cash = float("nan")
            fixed = float(r_hfq.iloc[idx])
        rows.append(
            {
                "date": raw_s.index[idx],
                "kind": kind,
                "cash_per_share": cash,
                "raw_return": float(r.iloc[idx]),
                "fixed_return": fixed,
            }
        )
        r.iloc[idx] = fixed

    events = pd.DataFrame(rows, columns=["date", "kind", "cash_per_share", "raw_return", "fixed_return"])
    return r, events

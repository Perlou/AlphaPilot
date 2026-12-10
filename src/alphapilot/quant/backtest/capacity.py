"""平方根法则冲击成本与策略容量曲线（迁移自 mini_quant/backtest/metrics.py）。"""

from collections.abc import Mapping
from typing import cast

import numpy as np
import numpy.typing as npt
import pandas as pd


def sqrt_impact_bp(
    participation: npt.ArrayLike,
    daily_vol: npt.ArrayLike,
    y_coeff: float = 1.0,
) -> npt.NDArray[np.float64]:
    """平方根法则冲击成本（bp）：Y · σ_daily · √(成交额 / 日均成交额)。"""
    vol_arr = np.asarray(daily_vol, dtype=float)
    part_arr = np.asarray(participation, dtype=float)
    return np.asarray(1e4 * y_coeff * vol_arr * np.sqrt(part_arr), dtype=float)


def capacity_curve(  # noqa: PLR0917
    trades: Mapping[pd.Timestamp, pd.Series],
    adv: pd.DataFrame,
    vol: pd.DataFrame,
    aums: npt.ArrayLike,
    years: float,
    y_coeff: float = 1.0,
) -> pd.DataFrame:
    """不同资金规模下的年化冲击成本拖累与最大单票参与率（英文列名）。"""
    rows: list[dict[str, float]] = []
    for aum in np.asarray(aums, dtype=float):
        drag = 0.0
        max_part = 0.0
        for dt, dw in trades.items():
            a_row = cast(pd.Series, adv.loc[dt])
            v_row = cast(pd.Series, vol.loc[dt])
            a = a_row.reindex(dw.index)
            s = v_row.reindex(dw.index).fillna(float(v_row.median()))
            part = (dw.abs() * float(aum) / a).replace([np.inf, -np.inf], np.nan).fillna(1.0)
            impact = sqrt_impact_bp(part.to_numpy(dtype=float), s.to_numpy(dtype=float), y_coeff)
            drag += float((dw.abs().to_numpy(dtype=float) * impact / 1e4).sum())
            max_part = max(max_part, float(part.max()))
        rows.append(
            {
                "aum": float(aum),
                "annual_impact_drag": drag / years if years > 0.0 else float("nan"),
                "max_participation": max_part,
            }
        )
    return pd.DataFrame(rows)


def capacity_at(curve: pd.DataFrame, alpha_annual: float, share: float = 0.5) -> float:
    """冲击成本吃掉 share 比例年化超额收益时的资金容量上限（对数线性插值）。"""
    if not (alpha_annual > 0.0):
        return 0.0
    limit = share * alpha_annual
    x = np.log(curve["aum"].to_numpy(dtype=float))
    y = curve["annual_impact_drag"].to_numpy(dtype=float)
    if y[0] >= limit:
        return float(np.exp(x[0]))
    if y[-1] < limit:
        return float("inf")
    return float(np.exp(np.interp(limit, y, x)))

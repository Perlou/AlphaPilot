"""组合优化基础函数（迁移自 phase-8 portfolio_utils.py）。"""

from collections.abc import Callable
from typing import Final

import numpy as np
import numpy.typing as npt
import pandas as pd

TRADING_DAYS: Final[int] = 252


def gmv_weights(sigma: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """全局最小方差组合权重（允许做空）：w = Σ⁻¹1 / 1'Σ⁻¹1。"""
    x = np.linalg.solve(sigma, np.ones(len(sigma), dtype=float))
    return np.asarray(x / x.sum(), dtype=float)


def tangency_weights(
    mu: npt.ArrayLike,
    sigma: npt.NDArray[np.float64],
    rf: float = 0.0,
) -> npt.NDArray[np.float64]:
    """切点组合权重（允许做空）：w ∝ Σ⁻¹(μ − rf)。"""
    x = np.linalg.solve(sigma, np.asarray(mu, dtype=float) - rf)
    return np.asarray(x / x.sum(), dtype=float)


def inverse_vol_weights(sigma: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """逆波动率加权：w_i ∝ 1 / √Σ_ii。"""
    iv = 1.0 / np.sqrt(np.diag(sigma))
    return np.asarray(iv / iv.sum(), dtype=float)


def risk_contribution(
    w: npt.ArrayLike,
    sigma: npt.NDArray[np.float64],
) -> npt.NDArray[np.float64]:
    """各资产风险贡献 RC_i = w_i (Σw)_i / σ_p，满足 Σ RC_i = σ_p。"""
    w_arr = np.asarray(w, dtype=float)
    sigma_p = float(np.sqrt(w_arr @ sigma @ w_arr))
    return np.asarray(w_arr * (sigma @ w_arr) / sigma_p, dtype=float)


def annualize(returns: pd.DataFrame) -> tuple[pd.Series, pd.DataFrame]:
    """日收益宽表 → 年化均值向量与年化协方差矩阵。"""
    return returns.mean() * TRADING_DAYS, returns.cov() * TRADING_DAYS


def walk_forward(
    returns: pd.DataFrame,
    weight_fn: Callable[[pd.DataFrame], npt.ArrayLike],
    *,
    lookback: int = 252,
    freq: str = "ME",
) -> tuple[pd.Series, pd.DataFrame, float]:
    """滚动估计 + 定期再平衡 + 权重漂移的样本外组合回测。"""
    dates = pd.DatetimeIndex(returns.index)
    period_end = returns.groupby(dates.to_period(freq[0])).tail(1).index
    rebal_dates = [d for d in period_end if int(dates.get_indexer(pd.Index([d]))[0]) >= lookback - 1][:-1]

    port: list[pd.Series] = []
    weights: dict[object, npt.NDArray[np.float64]] = {}
    turnovers: list[float] = []
    w_drift: npt.NDArray[np.float64] | None = None
    for k, d in enumerate(rebal_dates):
        i = int(dates.get_indexer(pd.Index([d]))[0])
        w = np.asarray(weight_fn(returns.iloc[i - lookback + 1 : i + 1]), dtype=float)
        weights[d] = w
        if w_drift is not None:
            turnovers.append(float(0.5 * np.abs(w - w_drift).sum()))
        nxt = rebal_dates[k + 1] if k + 1 < len(rebal_dates) else dates[-1]
        nxt_i = int(dates.get_indexer(pd.Index([nxt]))[0])
        hold = returns.iloc[i + 1 : nxt_i + 1]
        value = (1.0 + hold).cumprod().to_numpy(dtype=float) * w
        total = value.sum(axis=1)
        prev_total = np.r_[1.0, total[:-1]]
        port.append(pd.Series(total / prev_total - 1.0, index=hold.index, dtype=float))
        w_drift = value[-1] / total[-1]

    port_ret = pd.concat(port)
    years = len(port_ret) / TRADING_DAYS
    ann_turnover = float(np.sum(turnovers) / years) if years > 0.0 else float("nan")
    return port_ret, pd.DataFrame(weights, index=returns.columns).T, ann_turnover

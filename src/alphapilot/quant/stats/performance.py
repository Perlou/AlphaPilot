"""绩效分析指标（迁移自 bt_core.py、factor_tools.py 与 portfolio_utils.py，统一英文 snake_case 键）。"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import pandas as pd
from numpy.typing import ArrayLike

TRADING_DAYS: Final[int] = 252


@dataclass(frozen=True)
class DrawdownInfo:
    """最大回撤及其起止与修复时点。"""

    mdd: float
    peak: Any
    trough: Any
    recovery: Any


def drawdown_info(nav: pd.Series) -> DrawdownInfo:
    """计算净值序列的最大回撤及其前高、谷底与修复日期（未修复为 NaT）。"""
    clean = pd.Series(nav, dtype=float).dropna()
    if clean.empty:
        return DrawdownInfo(mdd=float("nan"), peak=pd.NaT, trough=pd.NaT, recovery=pd.NaT)
    dd = clean / clean.cummax() - 1.0
    trough_pos = int(np.argmin(dd.to_numpy(dtype=float)))
    trough: Any = clean.index[trough_pos]
    peak_pos = int(np.argmax(clean.iloc[: trough_pos + 1].to_numpy(dtype=float)))
    peak: Any = clean.index[peak_pos]
    peak_val = float(clean.iloc[peak_pos])
    after = clean.iloc[trough_pos:]
    recovered = after[after >= peak_val]
    recovery: Any = recovered.index[0] if len(recovered) > 0 else pd.NaT
    return DrawdownInfo(mdd=float(dd.iloc[trough_pos]), peak=peak, trough=trough, recovery=recovery)


def max_drawdown(ret: pd.Series) -> float:
    """收益序列的最大回撤（负数）；峰值从期初净值 1.0 算起，首日下跌也计入。"""
    clean = pd.Series(ret, dtype=float).dropna()
    if clean.empty:
        return float("nan")
    nav = (1.0 + clean).cumprod().to_numpy(dtype=float)
    peak = np.maximum.accumulate(np.r_[1.0, nav])[1:]
    return float((nav / peak - 1.0).min())


def max_drawdown_nav(nav: Sequence[float] | ArrayLike) -> float:
    """净值序列的最大回撤幅度（非负比例，例如从 1.2 跌到 0.8 返回 1/3）；空序列抛 ValueError。"""
    arr = np.asarray(nav, dtype=float)
    if arr.size == 0:
        raise ValueError("净值序列不能为空")
    running_max = np.maximum.accumulate(arr)
    drawdowns = 1.0 - arr / running_max
    return float(np.max(drawdowns))


def sharpe_ratio(ret: ArrayLike, periods: int = 1) -> float:
    """算术夏普比率；periods=1 表示不年化（PSR/DSR 公式使用）。"""
    arr = np.asarray(ret, dtype=float)
    arr = arr[np.isfinite(arr)]
    if arr.size < 2:
        return float("nan")
    sd = float(arr.std(ddof=1))
    return float(arr.mean() / sd * np.sqrt(periods)) if sd > 0.0 else float("nan")


def sharpe_geometric(ret: pd.Series, rf: float = 0.0, periods: int = TRADING_DAYS) -> float:
    """几何年化收益口径的 (CAGR - rf) / ann_vol（原 portfolio_utils.perf_stats 口径，显式区分）。"""
    clean = pd.Series(ret, dtype=float).dropna()
    if len(clean) < 2:
        return float("nan")
    years = len(clean) / periods
    total = float(np.prod(1.0 + clean.to_numpy(dtype=float)))
    ann_ret = total ** (1.0 / years) - 1.0 if years > 0.0 else float("nan")
    ann_vol = float(clean.std() * np.sqrt(periods))
    return (ann_ret - rf) / ann_vol if ann_vol > 0.0 else float("nan")


def performance_report(ret: pd.Series, rf_annual: float = 0.0, periods: int = TRADING_DAYS) -> pd.Series:
    """常用绩效报告（英文 snake_case 键，迁移自 bt_core.performance_report）。"""
    clean = pd.Series(ret, dtype=float).dropna()
    if clean.empty:
        return pd.Series(
            {
                "ann_ret": float("nan"),
                "ann_vol": float("nan"),
                "sharpe": float("nan"),
                "sortino": float("nan"),
                "max_dd": float("nan"),
                "dd_peak": pd.NaT,
                "dd_trough": pd.NaT,
                "dd_recovery": pd.NaT,
                "calmar": float("nan"),
                "win_rate_nonzero": float("nan"),
                "sharpe_t": float("nan"),
                "years": 0.0,
            }
        )
    rf = rf_annual / periods
    excess = clean - rf
    nav = (1.0 + clean).cumprod()
    years = len(clean) / periods

    cagr = float(nav.iloc[-1] ** (1.0 / years) - 1.0)
    vol = float(clean.std() * np.sqrt(periods))
    ex_std = float(excess.std())
    sharpe = float(excess.mean() / ex_std * np.sqrt(periods)) if ex_std > 0.0 else float("nan")
    downside = float(np.sqrt((np.minimum(excess.to_numpy(dtype=float), 0.0) ** 2).mean()))
    sortino = float(excess.mean() / downside * np.sqrt(periods)) if downside > 0.0 else float("nan")
    dd = drawdown_info(nav)
    calmar = cagr / abs(dd.mdd) if dd.mdd < 0.0 else float("nan")
    nonzero = clean[clean != 0.0]
    win_rate = float((nonzero > 0.0).mean()) if len(nonzero) > 0 else float("nan")

    return pd.Series(
        {
            "ann_ret": cagr,
            "ann_vol": vol,
            "sharpe": sharpe,
            "sortino": sortino,
            "max_dd": dd.mdd,
            "dd_peak": dd.peak,
            "dd_trough": dd.trough,
            "dd_recovery": dd.recovery,
            "calmar": calmar,
            "win_rate_nonzero": win_rate,
            "sharpe_t": sharpe * float(np.sqrt(years)) if np.isfinite(sharpe) else float("nan"),
            "years": years,
        }
    )


def perf_summary(
    ret: pd.Series,
    *,
    bench: pd.Series | None = None,
    rf_annual: float = 0.0,
    periods: int = 12,
) -> pd.Series:
    """简化绩效摘要（默认月频 periods=12，迁移自 factor_tools.perf_stats）。"""
    clean = pd.Series(ret, dtype=float).dropna()
    if clean.empty:
        return pd.Series(
            {
                "ann_ret": float("nan"),
                "ann_vol": float("nan"),
                "sharpe": float("nan"),
                "max_dd": float("nan"),
                "win_rate": float("nan"),
            }
        )
    nav = (1.0 + clean).cumprod()
    rf = rf_annual / periods
    excess = clean - rf
    sd = float(clean.std())
    ex_sd = float(excess.std())
    out: dict[str, float] = {
        "ann_ret": float(nav.iloc[-1] ** (periods / len(clean)) - 1.0),
        "ann_vol": float(sd * np.sqrt(periods)),
        "sharpe": float(excess.mean() / ex_sd * np.sqrt(periods)) if ex_sd > 0.0 else float("nan"),
        "max_dd": float((nav / nav.cummax() - 1.0).min()),
        "win_rate": float((clean > 0.0).mean()),
    }
    if bench is not None:
        aligned_r, aligned_b = clean.align(pd.Series(bench, dtype=float).dropna(), join="inner")
        if len(aligned_r) > 0:
            active = aligned_r - aligned_b
            te = float(active.std() * np.sqrt(periods))
            active_nav = (1.0 + active).cumprod()
            ann_active = float(active_nav.iloc[-1] ** (periods / len(active)) - 1.0)
            out["ann_excess"] = ann_active
            active_std = float(active.std())
            out["info_ratio"] = (
                float(active.mean() / active_std * np.sqrt(periods)) if active_std > 0.0 else float("nan")
            )
            out["tracking_error"] = te
    return pd.Series(out)


def extract_trades(pos: pd.Series, ret: pd.Series) -> pd.DataFrame:
    """将连续非零持仓切分为逐笔交易（含平仓后第一天收益以计入平仓成本）。"""
    held = (pos.abs() > 1e-12).to_numpy(dtype=bool)
    rows: list[dict[str, Any]] = []
    i, n = 0, len(pos)
    while i < n:
        if not held[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and held[j + 1]:
            j += 1
        k = min(j + 1, n - 1)
        trade_ret = float(np.prod(1.0 + ret.iloc[i : k + 1].to_numpy(dtype=float)) - 1.0)
        rows.append(
            {
                "entry": pos.index[i],
                "exit": pos.index[k],
                "days": j - i + 1,
                "ret": trade_ret,
                "closed": j + 1 < n,
            }
        )
        i = j + 1
    return pd.DataFrame(rows, columns=["entry", "exit", "days", "ret", "closed"])


def trade_stats(trades: pd.DataFrame) -> pd.Series:
    """按笔统计：交易笔数、胜率、盈亏比、Profit Factor 与平均持仓天数。"""
    if trades.empty:
        return pd.Series(
            {
                "n_trades": 0,
                "win_rate": float("nan"),
                "payoff_ratio": float("nan"),
                "profit_factor": float("nan"),
                "avg_days": float("nan"),
            }
        )
    r = trades["ret"]
    wins, losses = r[r > 0], r[r <= 0]
    loss_mean = float(losses.mean()) if len(losses) else 0.0
    payoff = float(wins.mean() / abs(loss_mean)) if len(wins) and loss_mean != 0.0 else float("nan")
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) and float(losses.sum()) != 0.0 else float("nan")
    return pd.Series(
        {
            "n_trades": len(r),
            "win_rate": float(len(wins) / len(r)),
            "payoff_ratio": payoff,
            "profit_factor": pf,
            "avg_days": float(trades["days"].mean()),
        }
    )


def annual_turnover(turnover: pd.Series, periods: int = TRADING_DAYS) -> float:
    """年化换手率 = Σ|Δw| / 年数。"""
    if len(turnover) == 0:
        return float("nan")
    return float(turnover.sum() / (len(turnover) / periods))


def cost_summary(bt: pd.DataFrame, periods: int = TRADING_DAYS) -> pd.Series:
    """成本拆解：年化换手、年化成本拖累、成本占比与盈亏平衡成本（bp）。"""
    years = len(bt) / periods
    to = annual_turnover(bt["turnover"], periods)
    drag = float(bt["cost"].sum() / years)
    gross_annual = float(bt["gross"].sum() / years)
    return pd.Series(
        {
            "annual_turnover": to,
            "annual_cost_drag": drag,
            "cost_ratio": drag / gross_annual if gross_annual > 0.0 else float("nan"),
            "breakeven_cost_bp": gross_annual / to * 1e4 if to > 0.0 else float("nan"),
        }
    )

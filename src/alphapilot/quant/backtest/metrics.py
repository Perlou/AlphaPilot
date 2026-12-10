"""回测绩效汇总与多重检验 DSR 封装（迁移自 mini_quant/backtest/metrics.py，英文键名）。"""

from collections.abc import Sequence
from typing import Any, Final

import numpy as np
import numpy.typing as npt
import pandas as pd

from alphapilot.quant.stats.multiple import expected_max_sr_from_trials, psr
from alphapilot.quant.stats.performance import performance_report, sharpe_ratio

PERIODS_MONTHLY: Final[int] = 12


def perf_summary(
    ret: pd.Series,
    bench: pd.Series | None = None,
    *,
    rf_annual: float = 0.0,
    periods: int = PERIODS_MONTHLY,
) -> dict[str, Any]:
    """返回绝对收益与相对基准的超额绩效摘要（英文 snake_case 键名）。"""
    s = ret.dropna().astype(float)
    if len(s) < 2:
        return {"n_periods": len(s)}
    rep = performance_report(s, rf_annual=rf_annual, periods=periods)
    out: dict[str, Any] = {
        "n_periods": len(s),
        "cagr": float(rep["ann_ret"]),
        "ann_vol": float(rep["ann_vol"]),
        "sharpe": float(rep["sharpe"]),
        "max_drawdown": float(rep["max_dd"]),
        "dd_peak": rep["dd_peak"],
        "dd_trough": rep["dd_trough"],
        "win_rate": float((s > 0.0).mean()),
    }
    if bench is not None:
        b = bench.reindex(s.index).astype(float)
        ex = (s - b).dropna()
        te = float(ex.std() * np.sqrt(periods))
        nav = float(np.prod(1.0 + s.to_numpy(dtype=float)))
        bnav = float(np.prod(1.0 + b.fillna(0.0).to_numpy(dtype=float)))
        years = len(s) / periods
        ex_std = float(ex.std())
        out.update(
            {
                "bench_cagr": bnav ** (1.0 / years) - 1.0,
                "excess_cagr": (nav / bnav) ** (1.0 / years) - 1.0,
                "excess_mean": float(ex.mean()),
                "tracking_error": te,
                "information_ratio": float(ex.mean() * periods / te) if te > 0.0 else float("nan"),
                "excess_t": float(ex.mean() / ex_std * np.sqrt(len(ex))) if ex_std > 0.0 else float("nan"),
                "excess_win_rate": float((ex > 0.0).mean()),
            }
        )
    return out


def trial_sharpes(trial_returns: Sequence[pd.Series]) -> npt.NDArray[np.float64]:
    """计算全部试验的单期 Sharpe 数组（用于 DSR）。"""
    return np.array([sharpe_ratio(r.dropna(), periods=1) for r in trial_returns], dtype=float)


def deflated(
    selected: pd.Series,
    trial_returns: Sequence[pd.Series],
    *,
    periods: int = PERIODS_MONTHLY,
) -> dict[str, float | int]:
    """返回观测 Sharpe、PSR(0)、期望最大 Sharpe 与 DSR。"""
    srs = trial_sharpes(trial_returns)
    sel = selected.dropna().to_numpy(dtype=float)
    e_max = expected_max_sr_from_trials(srs) if len(srs) > 1 else 0.0
    sr = sharpe_ratio(sel, periods=1)
    return {
        "n_trials": len(srs),
        "observed_sr": sr,
        "observed_sr_ann": sr * float(np.sqrt(periods)),
        "trial_sr_std": float(srs.std(ddof=1)) if len(srs) > 1 else float("nan"),
        "expected_max_sr": e_max,
        "expected_max_sr_ann": e_max * float(np.sqrt(periods)),
        "psr_gt_0": psr(sel, 0.0),
        "dsr": psr(sel, e_max),
    }

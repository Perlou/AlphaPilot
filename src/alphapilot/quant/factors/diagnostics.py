"""单因子快速诊断：Rank IC、ICIR、t 值、分层多空与单调性（英文键名）。"""

from collections.abc import Mapping

import pandas as pd

from alphapilot.quant.stats.ic import ic_summary, quantile_returns, rank_ic_series


def ic_series(clean: Mapping[str, pd.DataFrame], fwd: pd.DataFrame) -> pd.DataFrame:
    """计算各因子逐期 Rank IC 宽表。"""
    return pd.DataFrame({name: rank_ic_series(df, fwd) for name, df in clean.items()})


def ic_table(clean: Mapping[str, pd.DataFrame], fwd: pd.DataFrame, n_groups: int = 5) -> pd.DataFrame:
    """每个因子一行：ic_mean、ic_std、icir、t、pos_ratio、n、long_short_mean、monotonicity。"""
    rows: dict[str, pd.Series] = {}
    group_idx = list(range(1, n_groups + 1))
    group_rank = pd.Series(group_idx, index=group_idx, dtype=float)
    for name, df in clean.items():
        summary = ic_summary(rank_ic_series(df, fwd))
        q = quantile_returns(df, fwd, n_groups=n_groups)
        summary["long_short_mean"] = float(q["long_short"].mean()) if "long_short" in q else float("nan")
        if all(g in q.columns for g in group_idx):
            summary["monotonicity"] = float(q[group_idx].mean().corr(group_rank))
        else:
            summary["monotonicity"] = float("nan")
        rows[name] = summary
    return pd.DataFrame(rows).T


def diagnose(table: pd.DataFrame, min_abs_t: float = 2.0) -> pd.Series:
    """规则化单因子结论：effective / reversed / insignificant。"""
    verdicts: dict[object, str] = {}
    for idx, row in table.iterrows():
        t_val = float(row["t"])
        ic_mean = float(row["ic_mean"])
        if abs(t_val) < min_abs_t:
            verdicts[idx] = "insignificant"
        else:
            verdicts[idx] = "effective" if ic_mean > 0.0 else "reversed"
    return pd.Series(verdicts, name="verdict")

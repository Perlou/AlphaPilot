"""IC、分层收益、覆盖率与截面相关性（迁移自 factor_tools.py 与 ai_tools.py）。"""

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
import statsmodels.api as sm
from scipy import stats


@dataclass(frozen=True)
class ICStats:
    """IC 序列汇总统计量。"""

    ic: float
    icir: float
    t: float
    p: float
    n: int
    pos: float


def rank_ic_series(
    factor: pd.DataFrame,
    fwd: pd.DataFrame,
    *,
    method: Literal["rank", "pearson"] = "rank",
    min_obs: int = 20,
) -> pd.Series:
    """逐期截面相关系数。method='rank' 为 Spearman Rank IC，'pearson' 为 Pearson IC。"""
    f, r = factor.align(fwd, join="inner")
    ok = f.notna() & r.notna()
    f = f.where(ok)
    r = r.where(ok)
    if method == "rank":
        f = f.rank(axis=1)
        r = r.rank(axis=1)
    fc = f.sub(f.mean(axis=1), axis=0)
    rc = r.sub(r.mean(axis=1), axis=0)
    denom = np.sqrt((fc**2).sum(axis=1) * (rc**2).sum(axis=1))
    with np.errstate(divide="ignore", invalid="ignore"):
        ic: pd.Series = (fc * rc).sum(axis=1) / denom
    return ic.where(ok.sum(axis=1) >= min_obs)


def ic_stats(ic: pd.Series) -> ICStats:
    """IC 序列的均值、ICIR、t 值与双侧 p 值（假设各期独立；n<3 或标准差为 0 时返回 NaN）。"""
    clean = pd.Series(ic, dtype=float).dropna()
    n = len(clean)
    if n < 3:
        return ICStats(ic=float("nan"), icir=float("nan"), t=float("nan"), p=float("nan"), n=n, pos=float("nan"))
    sd = float(clean.std())
    if sd == 0.0 or not np.isfinite(sd):
        return ICStats(ic=float("nan"), icir=float("nan"), t=float("nan"), p=float("nan"), n=n, pos=float("nan"))
    mean = float(clean.mean())
    icir = mean / sd
    t_val = icir * float(np.sqrt(n))
    p_val = float(2.0 * stats.t.sf(abs(t_val), df=n - 1))
    pos = float((clean > 0).mean())
    return ICStats(ic=mean, icir=icir, t=t_val, p=p_val, n=n, pos=pos)


def split_half(ic: pd.Series) -> tuple[ICStats, ICStats]:
    """按样本期数等分为前后两半段分别统计 IC（与 qtc 09 课 h = len // 2 一致）。"""
    clean = pd.Series(ic, dtype=float).dropna()
    mid = len(clean) // 2
    return ic_stats(clean.iloc[:mid]), ic_stats(clean.iloc[mid:])


def ic_summary(ic: pd.Series) -> pd.Series:
    """单因子 IC 汇总（英文 snake_case 键：ic_mean, ic_std, icir, t, pos_ratio, n）。"""
    clean = pd.Series(ic, dtype=float).dropna()
    n = len(clean)
    if n == 0:
        return pd.Series(
            {
                "ic_mean": float("nan"),
                "ic_std": float("nan"),
                "icir": float("nan"),
                "t": float("nan"),
                "pos_ratio": float("nan"),
                "n": 0,
            }
        )
    mean = float(clean.mean())
    sd = float(clean.std())
    icir = mean / sd if sd > 0.0 else float("nan")
    t_val = icir * float(np.sqrt(n)) if np.isfinite(icir) else float("nan")
    return pd.Series(
        {
            "ic_mean": mean,
            "ic_std": sd,
            "icir": icir,
            "t": t_val,
            "pos_ratio": float((clean > 0).mean()),
            "n": n,
        }
    )


def nw_tstat(x: pd.Series, lags: int) -> float:
    """均值的 Newey-West HAC t 统计量（重叠样本或自相关时使用）。"""
    clean = pd.Series(x, dtype=float).dropna()
    if len(clean) < 2:
        return float("nan")
    res = sm.OLS(clean.to_numpy(dtype=float), np.ones(len(clean), dtype=float)).fit(
        cov_type="HAC", cov_kwds={"maxlags": lags}
    )
    return float(res.tvalues[0])


def quantile_labels(factor: pd.Series, n_groups: int = 5) -> pd.Series:
    """按因子值等分为 1..n_groups 组（1 = 因子值最低）。"""
    clean = factor.dropna()
    return pd.qcut(clean.rank(method="first"), n_groups, labels=range(1, n_groups + 1)).astype(int)


def quantile_returns(
    factor: pd.DataFrame,
    ret: pd.DataFrame,
    *,
    n_groups: int = 5,
    min_obs: int = 30,
) -> pd.DataFrame:
    """分层回测：每期各组等权平均收益，列 1..n_groups 与 'long_short'（顶组 - 底组）。"""
    rows: dict[object, pd.Series] = {}
    for d in factor.index:
        if d not in ret.index:
            continue
        f_row = factor.loc[d]
        r_row = ret.loc[d]
        ok = f_row.notna() & r_row.notna()
        if int(ok.sum()) < min_obs:
            continue
        groups = quantile_labels(f_row[ok], n_groups)
        rows[d] = r_row[ok].groupby(groups).mean()
    if not rows:
        cols: list[object] = [*range(1, n_groups + 1), "long_short"]
        return pd.DataFrame(columns=cols)
    grp = pd.DataFrame(rows).T
    grp["long_short"] = grp[n_groups] - grp[1]
    return grp


def coverage(factor: pd.DataFrame, mask: pd.DataFrame) -> float:
    """可交易股票池中因子值非 NaN 的各期平均覆盖率。"""
    f, m = factor.align(mask, join="inner")
    m_bool = m.fillna(False).astype(bool)
    denom = m_bool.sum(axis=1)
    valid = (f.notna() & m_bool).sum(axis=1)
    ratios = (valid / denom.where(denom > 0)).dropna()
    return float(ratios.mean()) if len(ratios) > 0 else 0.0


def mean_cs_corr(
    a: pd.DataFrame,
    b: pd.DataFrame,
    *,
    method: Literal["spearman", "pearson"] = "spearman",
    min_obs: int = 20,
) -> float:
    """两个因子宽表在各期截面上相关系数的均值。"""
    ic_method: Literal["rank", "pearson"] = "rank" if method == "spearman" else "pearson"
    series = rank_ic_series(a, b, method=ic_method, min_obs=min_obs).dropna()
    return float(series.mean()) if len(series) > 0 else float("nan")

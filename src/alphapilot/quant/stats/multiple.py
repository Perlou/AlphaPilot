"""多重检验校正：Holm、Benjamini-Hochberg、PSR 与 Deflated Sharpe Ratio（迁移自 bt_core.py 与 ai_tools.py）。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy import stats

from alphapilot.quant.stats.performance import sharpe_ratio

EULER_GAMMA: Final[float] = 0.5772156649015329


def holm(pvals: ArrayLike) -> NDArray[np.float64]:
    """Holm-Bonferroni 校正后的 p 值（控制族错误率 FWER）。"""
    p = np.asarray(pvals, dtype=float)
    m = p.size
    if m == 0:
        return np.empty(0, dtype=np.float64)
    order = np.argsort(p, kind="mergesort")
    adj = np.empty(m, dtype=np.float64)
    running = 0.0
    for k, i in enumerate(order):
        running = max(running, (m - k) * float(p[i]))
        adj[i] = min(1.0, running)
    return adj


def benjamini_hochberg(pvals: ArrayLike) -> NDArray[np.float64]:
    """Benjamini-Hochberg 校正后的 q 值（控制错误发现率 FDR）。"""
    p = np.asarray(pvals, dtype=float)
    m = p.size
    if m == 0:
        return np.empty(0, dtype=np.float64)
    order = np.argsort(p, kind="mergesort")
    q = np.empty(m, dtype=np.float64)
    prev = 1.0
    for k in range(m - 1, -1, -1):
        i = int(order[k])
        prev = min(prev, float(p[i]) * m / (k + 1))
        q[i] = prev
    return q


def psr_from_moments(
    sr: float,
    n_obs: int,
    *,
    skew: float = 0.0,
    kurt: float = 3.0,
    sr_benchmark: float = 0.0,
) -> float:
    """由单期夏普与前四阶矩计算 Probabilistic Sharpe Ratio。"""
    if n_obs <= 1 or not np.isfinite(sr):
        return float("nan")
    denom = float(np.sqrt(max(1e-12, 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr**2)))
    return float(stats.norm.cdf((sr - sr_benchmark) * np.sqrt(n_obs - 1) / denom))


def psr(ret: ArrayLike, sr_benchmark: float = 0.0) -> float:
    """由单期收益序列计算 PSR（非超额峰度，正态为 3）。"""
    arr = np.asarray(ret, dtype=float)
    arr = arr[np.isfinite(arr)]
    if arr.size <= 1:
        return float("nan")
    sr = sharpe_ratio(arr, periods=1)
    skew = float(stats.skew(arr))
    kurt = float(stats.kurtosis(arr, fisher=False))
    return psr_from_moments(sr, int(arr.size), skew=skew, kurt=kurt, sr_benchmark=sr_benchmark)


def expected_max_sr(n_trials: int, sr_std: float) -> float:
    """N 次独立零效应试验中最大单期夏普的期望（Bailey & López de Prado 近似；n≤1 或 sr_std 非法时返回 0.0）。"""
    if n_trials <= 1 or not np.isfinite(sr_std) or sr_std <= 0.0:
        return 0.0
    z1 = float(stats.norm.ppf(1.0 - 1.0 / n_trials))
    z2 = float(stats.norm.ppf(1.0 - 1.0 / (n_trials * np.e)))
    return float(sr_std * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2))


def expected_max_sr_from_trials(trial_srs: ArrayLike, n_trials: int | None = None) -> float:
    """由试验夏普向量计算期望最大夏普（修复 K5：n≤1 或有效样本不足 2 时返回 0.0）。"""
    arr = np.asarray(trial_srs, dtype=float)
    arr = arr[np.isfinite(arr)]
    n = n_trials if n_trials is not None else int(arr.size)
    if n <= 1 or arr.size < 2:
        return 0.0
    sr_std = float(np.sqrt(arr.var(ddof=1)))
    return expected_max_sr(n, sr_std)


def deflated_sharpe(
    sr: float,
    n_obs: int,
    n_trials: int,
    sr_std: float,
    *,
    skew: float = 0.0,
    kurt: float = 3.0,
) -> float:
    """Deflated Sharpe Ratio：单期夏普 sr 显著超过 N 次试验最大期望基准的概率。"""
    sr0 = expected_max_sr(n_trials, sr_std)
    return psr_from_moments(sr, n_obs, skew=skew, kurt=kurt, sr_benchmark=sr0)


def deflated_sharpe_from_returns(ret: ArrayLike, trial_srs: ArrayLike, n_trials: int | None = None) -> float:
    """由收益序列与试验夏普列表计算 DSR（原 bt_core 签名）。"""
    sr0 = expected_max_sr_from_trials(trial_srs, n_trials=n_trials)
    return psr(ret, sr_benchmark=sr0)


@dataclass(frozen=True)
class Correction:
    """全局 ledger 水位线下的多重检验校正结果。"""

    n: int
    watermark: int
    sr_std: float
    p_holm: dict[int, float]
    q_bh: dict[int, float]
    dsr: dict[int, float]


def correct(
    targets: Sequence[int],
    ledger_p: Mapping[int, float],
    ledger_sr: Mapping[int, float],
    n_obs: Mapping[int, int],
    *,
    watermark: int,
    skew: Mapping[int, float] | None = None,
    kurt: Mapping[int, float] | None = None,
) -> Correction:
    """在全局 ledger（trial_id ≤ watermark）上计算 Holm、BH 与 DSR（quant-core.md §7）。

    ledger_p 包含所有 IS trial（无 p 值的按 1.0 计）；ledger_sr 仅含 status='ok' 的 factor.evaluate 试验的 ICIR。
    有效 SR 样本 < 2 或 sr_std ≤ 0/NaN 时，expected_max_sr 退化为 0.0（不产出 NaN）。
    """
    ids = sorted(tid for tid in ledger_p if tid <= watermark)
    if not ids:
        return Correction(n=0, watermark=watermark, sr_std=0.0, p_holm={}, q_bh={}, dsr={})

    p_vec = np.array([1.0 if not np.isfinite(ledger_p[tid]) else float(ledger_p[tid]) for tid in ids], dtype=float)
    adj_holm = holm(p_vec)
    adj_bh = benjamini_hochberg(p_vec)
    idx_map = {tid: idx for idx, tid in enumerate(ids)}

    sr_vals = np.array(
        [float(v) for tid, v in ledger_sr.items() if tid <= watermark and np.isfinite(v)],
        dtype=float,
    )
    sr_std = float(np.sqrt(sr_vals.var(ddof=1))) if sr_vals.size >= 2 else 0.0
    if not np.isfinite(sr_std):
        sr_std = 0.0

    p_holm_out: dict[int, float] = {}
    q_bh_out: dict[int, float] = {}
    dsr_out: dict[int, float] = {}
    n_total = len(ids)

    for tid in targets:
        if tid not in idx_map:
            continue
        pos = idx_map[tid]
        p_holm_out[tid] = float(adj_holm[pos])
        q_bh_out[tid] = float(adj_bh[pos])
        if tid in ledger_sr and tid in n_obs and np.isfinite(ledger_sr[tid]):
            sr_val = abs(float(ledger_sr[tid]))
            sk = float(skew[tid]) if (skew is not None and tid in skew and np.isfinite(skew[tid])) else 0.0
            ku = float(kurt[tid]) if (kurt is not None and tid in kurt and np.isfinite(kurt[tid])) else 3.0
            dsr_out[tid] = deflated_sharpe(sr_val, int(n_obs[tid]), n_total, sr_std, skew=sk, kurt=ku)

    return Correction(
        n=n_total,
        watermark=watermark,
        sr_std=sr_std,
        p_holm=p_holm_out,
        q_bh=q_bh_out,
        dsr=dsr_out,
    )

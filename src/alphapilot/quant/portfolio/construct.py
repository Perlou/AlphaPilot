"""组合构建：分数 → 目标权重（TopN、等权/逆波动、换手上限、单票上限与停牌冻结）。"""

from typing import Final, Literal

import numpy as np
import pandas as pd

from alphapilot.quant.portfolio.optimize import inverse_vol_weights

EPS: Final[float] = 1e-9


def topn_weights(
    scores: pd.Series,
    n: int,
    weighting: Literal["equal", "inverse_vol"] | str = "equal",
    vol: pd.Series | None = None,
) -> pd.Series:
    """选取分数最高的 n 只股票；equal 等权，inverse_vol 按波动率倒数加权。"""
    s = scores.dropna()
    if len(s) < n:
        raise ValueError(f"有效分数只有 {len(s)} 个，不足 {n} 只")
    chosen = s.nlargest(n).index
    if weighting == "equal" or vol is None:
        return pd.Series(1.0 / n, index=chosen, dtype=float)
    if weighting == "inverse_vol":
        v = vol.reindex(chosen)
        v = v.fillna(float(v.median())).clip(lower=1e-4)
        w = inverse_vol_weights(np.diag(v.to_numpy(dtype=float) ** 2))
        return pd.Series(w, index=chosen, dtype=float)
    raise ValueError(f"未知加权方式：{weighting}")


def one_way_turnover(target: pd.Series, current: pd.Series) -> float:
    """单边换手率 = 0.5 × Σ|w_target − w_current|。"""
    idx = target.index.union(current.index)
    diff = target.reindex(idx, fill_value=0.0) - current.reindex(idx, fill_value=0.0)
    return float(diff.abs().sum() / 2.0)


def limit_turnover(target: pd.Series, current: pd.Series, max_turnover: float) -> pd.Series:
    """单边换手超过上限时，按比例向目标移动：w = current + λ(target − current)。"""
    idx = target.index.union(current.index)
    t = target.reindex(idx, fill_value=0.0)
    c = current.reindex(idx, fill_value=0.0)
    turnover = float((t - c).abs().sum() / 2.0)
    lam = min(1.0, max_turnover / turnover) if turnover > 0.0 else 1.0
    w = c + lam * (t - c)
    return w[w > EPS]


def cap_weights(w: pd.Series, max_w: float, fixed: pd.Index | None = None) -> pd.Series:
    """单票权重上限：超限部分按比例再分配给未触顶的非冻结股票。"""
    out = w.copy()
    fixed_idx = pd.Index([]) if fixed is None else fixed.intersection(out.index)
    for _ in range(50):
        free = out.index.difference(fixed_idx)
        free_w = out.loc[free]
        over = free_w[free_w > max_w + EPS]
        if over.empty:
            break
        excess = float((over - max_w).sum())
        out.loc[over.index] = max_w
        room = free_w[free_w < max_w - EPS]
        if room.empty:
            raise ValueError(f"单票上限 {max_w:.1%} 过低，无法满仓")
        out.loc[room.index] = out.loc[room.index] + excess * room / float(room.sum())
    return out


def drift_weights(w: pd.Series, ret: pd.Series) -> pd.Series:
    """持有一期后的权重漂移：w_i (1 + r_i) / Σ w_j (1 + r_j)。"""
    if w.empty:
        return w
    v = w * (1.0 + ret.reindex(w.index).fillna(0.0))
    return v / float(v.sum())


class TopNPortfolio:
    """TopN 组合构建器（实现 quant.contracts.PortfolioConstructor）。"""

    def __init__(
        self,
        n_top: int = 20,
        max_weight: float = 0.10,
        max_turnover: float = 1.0,
        weighting: str = "equal",
    ) -> None:
        if n_top * max_weight < 1.0 - EPS:
            raise ValueError(f"n_top × max_weight = {n_top * max_weight:.2f} < 1，无法满仓")
        self.n_top = n_top
        self.max_weight = max_weight
        self.max_turnover = max_turnover
        self.weighting = weighting

    def target_weights(
        self,
        scores: pd.Series,
        current: pd.Series,
        sellable: pd.Series | None = None,
        vol: pd.Series | None = None,
    ) -> pd.Series:
        cur = current[current > EPS] if len(current) else pd.Series(dtype=float)
        cur_sum = float(cur.sum()) if len(cur) else 0.0
        if len(cur) and cur_sum > EPS:
            cur = cur / cur_sum
        frozen = pd.Series(dtype=float)
        if sellable is not None and len(cur):
            ok = sellable.reindex(cur.index).fillna(False).astype(bool)
            frozen = cur[~ok]
        avail = 1.0 - float(frozen.sum())
        cand = scores.drop(frozen.index, errors="ignore")
        ideal = topn_weights(cand, self.n_top, self.weighting, vol) * avail
        ideal = pd.concat([ideal, frozen])
        target = ideal if cur_sum < 0.5 else limit_turnover(ideal, cur, self.max_turnover)
        target = target / float(target.sum())
        target = cap_weights(target, self.max_weight, fixed=frozen.index)
        target = target / float(target.sum())
        if cur_sum >= 0.5:
            to = one_way_turnover(target, cur)
            if to > self.max_turnover + 1e-12:
                target = limit_turnover(target, cur, self.max_turnover)
                target = target / float(target.sum())
        return target.sort_values(ascending=False).rename("weight")

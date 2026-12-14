"""评测数据集生成器：植入信号面板（planted_panel）与零信号面板（null_panel；testing-and-evals.md §8.3–§8.4）。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd

from alphapilot.data.panel import FactorPanel
from alphapilot.data.sources.synthetic import synthetic_panel

PlantKind = Literal["lowvol", "lowturn", "reversal"]


@dataclass(frozen=True)
class PlantedDataset:
    """带真值信号宽表的植入合成面板（用于客观计算召回率 recall_IS / recall_full）。"""

    panel: FactorPanel
    planted_signals: dict[str, pd.DataFrame]  # plant_name -> (dates x codes) 潜在信号矩阵
    spec_hash: str


def planted_panel(
    *,
    n_stocks: int = 60,
    seed: int = 101,
    plants: Sequence[PlantKind] = ("lowvol",),
    strength: Literal["strong", "medium", "weak"] = "strong",
) -> PlantedDataset:
    """生成带植入信号的合成 FactorPanel（is_synthetic=True，严格无前视偏差）。"""
    base = synthetic_panel(n=n_stocks, seed=seed)
    dates = base.dates
    codes = list(base.codes)
    n_t = len(dates)
    n_s = len(codes)

    rng = np.random.default_rng(seed)
    base_sigma = rng.uniform(0.008, 0.032, size=n_s)
    base_turn = rng.uniform(0.005, 0.05, size=n_s)
    beta = rng.uniform(0.7, 1.3, size=n_s)

    mkt = rng.normal(0.0002, 0.010, size=n_t)
    eps = rng.normal(0.0, 1.0, size=(n_t, n_s))
    turn_arr = np.clip(base_turn[None, :] * np.exp(rng.normal(0.0, 0.12, size=(n_t, n_s))), 0.001, 0.25)

    # 原始零信号基准收益 r0（用于反转信号构造，避免反馈循环）
    r0 = beta[None, :] * mkt[:, None] + base_sigma[None, :] * eps
    ret_arr = r0.copy()

    kappa_scale = {"strong": 1.0, "medium": 0.55, "weak": 0.25}[strength]
    planted_signals: dict[str, pd.DataFrame] = {}

    if "lowvol" in plants:
        sig_vol = -(base_sigma - base_sigma.mean()) / (base_sigma.std() + 1e-12)
        sig_mat = np.broadcast_to(sig_vol[None, :], (n_t, n_s)).copy()
        ret_arr[1:] = ret_arr[1:] + 0.012 * (0.09 * kappa_scale) * sig_mat[:-1]
        planted_signals["lowvol"] = pd.DataFrame(sig_mat, index=dates, columns=codes)

    if "lowturn" in plants:
        sig_turn = -(turn_arr - turn_arr.mean(axis=1, keepdims=True)) / (turn_arr.std(axis=1, keepdims=True) + 1e-12)
        ret_arr[1:] = ret_arr[1:] + 0.012 * (0.20 * kappa_scale) * sig_turn[:-1]
        planted_signals["lowturn"] = pd.DataFrame(sig_turn, index=dates, columns=codes)

    if "reversal" in plants:
        r0_df = pd.DataFrame(r0, index=dates, columns=codes)
        rev_raw = -r0_df.rolling(5, min_periods=5).sum().fillna(0.0).to_numpy(dtype=float)
        rev_z = (rev_raw - rev_raw.mean(axis=1, keepdims=True)) / (rev_raw.std(axis=1, keepdims=True) + 1e-12)
        ret_arr[1:] = ret_arr[1:] + 0.012 * (0.22 * kappa_scale) * rev_z[:-1]
        planted_signals["reversal"] = pd.DataFrame(rev_z, index=dates, columns=codes)

    ret_arr = np.clip(ret_arr, -0.095, 0.095)
    close_arr = 10.0 * np.cumprod(1.0 + ret_arr, axis=0)
    open_arr = close_arr / (1.0 + ret_arr * 0.5)
    high_arr = np.maximum(open_arr, close_arr) * 1.01
    low_arr = np.minimum(open_arr, close_arr) * 0.99
    float_sh = base.float_shares.to_numpy(dtype=float)
    vol_arr = np.maximum(100.0, turn_arr * float_sh)
    amt_arr = vol_arr * close_arr

    panel = FactorPanel(
        open=pd.DataFrame(open_arr, index=dates, columns=codes),
        high=pd.DataFrame(high_arr, index=dates, columns=codes),
        low=pd.DataFrame(low_arr, index=dates, columns=codes),
        close=pd.DataFrame(close_arr, index=dates, columns=codes),
        adj_factor=pd.DataFrame(1.0, index=dates, columns=codes),
        volume=pd.DataFrame(vol_arr, index=dates, columns=codes),
        amount=pd.DataFrame(amt_arr, index=dates, columns=codes),
        float_shares=base.float_shares.copy(),
        total_shares=base.total_shares.copy(),
        info=base.info.copy(),
        fin=base.fin.copy(),
        bench=base.bench.copy(),
        is_synthetic=True,
        notes=list(base.notes),
        snapshot_id=f"snap_eval_planted_{seed}",
    )
    return PlantedDataset(
        panel=panel,
        planted_signals=planted_signals,
        spec_hash=f"planted:{n_stocks}:{seed}:{','.join(plants)}:{strength}",
    )


def null_panel(
    *,
    kind: Literal["shuffle", "noise"] = "noise",
    n_stocks: int = 60,
    seed: int = 201,
) -> FactorPanel:
    """生成零信号合成面板（testing-and-evals.md §8.4：shuffle 截面打乱 / noise 纯噪声）。"""
    base = synthetic_panel(n=n_stocks, seed=seed)
    dates = base.dates
    codes = list(base.codes)
    n_t = len(dates)
    n_s = len(codes)
    rng = np.random.default_rng(seed)

    if kind == "shuffle":
        # 每日独立在横截面上随机置换收益，保留市场波动聚集但彻底破坏个股可预测性
        base_ret = base.daily_ret.fillna(0.0).to_numpy(dtype=float).copy()
        for t in range(n_t):
            rng.shuffle(base_ret[t])
        ret_arr = np.clip(base_ret, -0.095, 0.095)
    else:
        # 纯同方差零均值噪声：任何仅用 t 及之前信息的因子真实 IC = 0
        mkt = rng.normal(0.0, 0.010, size=n_t)
        eps = rng.normal(0.0, 0.015, size=(n_t, n_s))
        ret_arr = np.clip(mkt[:, None] + eps, -0.095, 0.095)

    close_arr = 10.0 * np.cumprod(1.0 + ret_arr, axis=0)
    open_arr = close_arr / (1.0 + ret_arr * 0.5)
    high_arr = np.maximum(open_arr, close_arr) * 1.01
    low_arr = np.minimum(open_arr, close_arr) * 0.99
    turn_arr = np.clip(0.02 * np.exp(rng.normal(0.0, 0.15, size=(n_t, n_s))), 0.001, 0.20)
    float_sh = base.float_shares.to_numpy(dtype=float)
    vol_arr = np.maximum(100.0, turn_arr * float_sh)
    amt_arr = vol_arr * close_arr

    return FactorPanel(
        open=pd.DataFrame(open_arr, index=dates, columns=codes),
        high=pd.DataFrame(high_arr, index=dates, columns=codes),
        low=pd.DataFrame(low_arr, index=dates, columns=codes),
        close=pd.DataFrame(close_arr, index=dates, columns=codes),
        adj_factor=pd.DataFrame(1.0, index=dates, columns=codes),
        volume=pd.DataFrame(vol_arr, index=dates, columns=codes),
        amount=pd.DataFrame(amt_arr, index=dates, columns=codes),
        float_shares=base.float_shares.copy(),
        total_shares=base.total_shares.copy(),
        info=base.info.copy(),
        fin=base.fin.copy(),
        bench=base.bench.copy(),
        is_synthetic=True,
        notes=list(base.notes),
        snapshot_id=f"snap_eval_null_{kind}_{seed}",
    )

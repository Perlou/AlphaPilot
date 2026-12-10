"""因子截面预处理：MAD 去极值 → Z-score → 行业市值中性化 → 再 Z-score（迁移自 factor_tools.py）。"""

import numpy as np
import pandas as pd

from alphapilot.quant.contracts import FactorPanelLike


def winsorize_mad(x: pd.Series, n: float = 3.0) -> pd.Series:
    """MAD 去极值：截断到 中位数 ± n × 1.4826 × MAD。"""
    med = float(x.median())
    mad = float((x - med).abs().median())
    if not np.isfinite(mad) or mad == 0.0:
        return x
    bound = n * 1.4826 * mad
    return x.clip(med - bound, med + bound)


def zscore(x: pd.Series) -> pd.Series:
    """截面 Z-score 标准化。"""
    sd = float(x.std())
    if sd > 0.0:
        return (x - float(x.mean())) / sd
    return x * 0.0


def neutralize(f: pd.Series, sector: pd.Series, log_mcap: pd.Series) -> pd.Series:
    """对行业哑变量 + 对数市值做 OLS 截面回归并返回残差（不加常数项）。"""
    df = pd.concat([f.rename("f"), sector.rename("sec"), log_mcap.rename("lnmv")], axis=1).dropna()
    if df.empty:
        return pd.Series(np.nan, index=f.index, dtype=float)
    x_mat = pd.get_dummies(df["sec"], dtype=float)
    x_mat["lnmv"] = df["lnmv"].astype(float)
    x_arr = x_mat.to_numpy(dtype=float)
    y_arr = df["f"].to_numpy(dtype=float)
    beta, *_ = np.linalg.lstsq(x_arr, y_arr, rcond=None)
    resid = pd.Series(y_arr - x_arr @ beta, index=df.index, dtype=float)
    return resid.reindex(f.index)


def preprocess_cross_section(
    x: pd.Series,
    sector: pd.Series,
    log_mcap: pd.Series,
    *,
    n_mad: float = 3.0,
    neutral: bool = True,
    size_neutral: bool = True,
) -> dict[str, pd.Series]:
    """单个截面逐步预处理，返回各中间阶段结果：raw / winsorized / zscore / neutralized。"""
    clean = x.replace([np.inf, -np.inf], np.nan).dropna()
    steps: dict[str, pd.Series] = {"raw": clean}
    w = winsorize_mad(clean, n_mad)
    steps["winsorized"] = w
    z = zscore(w)
    steps["zscore"] = z
    if neutral:
        lnmv = log_mcap.reindex(z.index) if size_neutral else log_mcap.reindex(z.index) * 0.0
        steps["neutralized"] = zscore(neutralize(z, sector.reindex(z.index), lnmv).dropna())
    return steps


def preprocess(
    raw: pd.DataFrame,
    panel: FactorPanelLike,
    mask: pd.DataFrame | None = None,
    *,
    neutral: bool = True,
    n_mad: float = 3.0,
    min_obs: int = 30,
    size_neutral: bool = True,
) -> pd.DataFrame:
    """逐个截面预处理宽表因子。"""
    mcap_reidx = panel.mcap.reindex(raw.index)
    lnmv_arr = np.log(mcap_reidx.to_numpy(dtype=float))
    lnmv = pd.DataFrame(lnmv_arr, index=mcap_reidx.index, columns=mcap_reidx.columns)
    if not size_neutral:
        lnmv = lnmv * 0.0
    sector = panel.info["sector"]
    out = pd.DataFrame(np.nan, index=raw.index, columns=raw.columns, dtype=float)
    for dt in raw.index:
        x = raw.loc[dt]
        if mask is not None:
            x = x.where(mask.loc[dt])
        x = x.replace([np.inf, -np.inf], np.nan).dropna()
        if len(x) < min_obs:
            continue
        x = zscore(winsorize_mad(x, n_mad))
        if neutral:
            lnmv_row: pd.Series = lnmv.loc[dt]
            x = zscore(neutralize(x, sector.reindex(x.index), lnmv_row.reindex(x.index)).dropna())
        out.loc[dt, x.index] = x.to_numpy(dtype=float)
    return out


def preprocess_panel(
    raw: pd.DataFrame,
    panel: FactorPanelLike,
    mask: pd.DataFrame | None = None,
    *,
    neutral: bool = True,
    size_neutral: bool = True,
) -> pd.DataFrame:
    """宽表面板预处理便捷别名（兼容 mini_quant 接口）。"""
    return preprocess(raw, panel, mask, neutral=neutral, size_neutral=size_neutral)


def preprocess_all(
    factors: dict[str, pd.DataFrame],
    panel: FactorPanelLike,
    mask: pd.DataFrame | None = None,
    *,
    neutral: bool = True,
) -> dict[str, pd.DataFrame]:
    """批量预处理多个因子（size 因子自动跳过市值中性化）。"""
    return {k: preprocess(v, panel, mask, neutral=neutral, size_neutral=(k != "size")) for k, v in factors.items()}

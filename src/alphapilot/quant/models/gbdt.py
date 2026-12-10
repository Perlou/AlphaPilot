"""GBDT 工厂：优先 LightGBM，导入失败（含 macOS OSError 缺 libomp，R11）降级 sklearn HGB。"""

import warnings
from collections.abc import Sequence
from typing import Any, Final, Literal

import numpy as np
import pandas as pd
import structlog

logger = structlog.get_logger(__name__)

GBDT_PARAMS: Final[dict[str, float | int]] = {
    "n_estimators": 200,
    "learning_rate": 0.03,
    "num_leaves": 15,
    "min_child_samples": 100,
    "subsample": 0.8,
    "colsample_bytree": 0.8,
    "reg_lambda": 10.0,
}


def _try_import_lightgbm() -> Any | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import lightgbm as lgb  # type: ignore[import-not-found]

        return lgb
    except Exception:
        return None


_LGB = _try_import_lightgbm()
HAS_LGB: bool = _LGB is not None


def gbdt_backend() -> Literal["LightGBM", "sklearn HistGradientBoosting"]:
    """返回当前可用的 GBDT 后端名称。"""
    return "LightGBM" if HAS_LGB else "sklearn HistGradientBoosting"


def _hgb_kwargs(params: dict[str, float | int], seed: int) -> dict[str, Any]:
    """将 LightGBM 参数映射到 sklearn HistGradientBoosting（强制 early_stopping=False，防泄漏 K8）。"""
    return {
        "max_iter": int(params["n_estimators"]),
        "learning_rate": float(params["learning_rate"]),
        "max_leaf_nodes": int(params["num_leaves"]),
        "min_samples_leaf": int(params["min_child_samples"]),
        "l2_regularization": float(params["reg_lambda"]),
        "max_features": float(params["colsample_bytree"]),
        "early_stopping": False,
        "random_state": seed,
    }


def make_regressor(seed: int = 42, *, n_jobs: int = 4, **overrides: float | int) -> Any:
    """构造 GBDT 回归器：优先 LightGBM，失败时自动降级为 HistGradientBoostingRegressor。"""
    params = {**GBDT_PARAMS, **overrides}
    if HAS_LGB and _LGB is not None:
        return _LGB.LGBMRegressor(
            objective="regression",
            subsample_freq=1,
            random_state=seed,
            verbose=-1,
            n_jobs=n_jobs,
            **params,
        )
    from sklearn.ensemble import HistGradientBoostingRegressor

    logger.debug("models.gbdt_fallback", backend="HistGradientBoostingRegressor")
    return HistGradientBoostingRegressor(**_hgb_kwargs(params, seed))


def make_classifier(seed: int = 42, *, n_jobs: int = 4, **overrides: float | int) -> Any:
    """构造 GBDT 二分类器：优先 LightGBM，失败时自动降级为 HistGradientBoostingClassifier。"""
    params = {**GBDT_PARAMS, **overrides}
    if HAS_LGB and _LGB is not None:
        return _LGB.LGBMClassifier(
            objective="binary",
            subsample_freq=1,
            random_state=seed,
            verbose=-1,
            n_jobs=n_jobs,
            **params,
        )
    from sklearn.ensemble import HistGradientBoostingClassifier

    logger.debug("models.gbdt_fallback", backend="HistGradientBoostingClassifier")
    return HistGradientBoostingClassifier(**_hgb_kwargs(params, seed))


def gain_importance(model: Any, names: Sequence[str]) -> pd.Series:
    """计算 MDI (gain) 归一化特征重要性。"""
    if HAS_LGB and hasattr(model, "booster_"):
        g = np.asarray(model.booster_.feature_importance(importance_type="gain"), dtype=float)
    else:
        g = np.zeros(len(names), dtype=float)
        for iteration in model._predictors:
            for tree in iteration:
                nodes = tree.nodes
                split = nodes["is_leaf"] == 0
                np.add.at(g, nodes["feature_idx"][split], nodes["gain"][split])
    s = pd.Series(g, index=list(names), dtype=float)
    total = float(s.sum())
    return s / total if total > 0.0 else s

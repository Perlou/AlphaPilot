"""截面打分模型库（equal / icw / ridge / hgb / gbdt；hgb 显式 early_stopping=False 修复 K8）。"""

from typing import Any, Final, Literal, Self, cast

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge

from alphapilot.quant.contracts import Model
from alphapilot.quant.models.gbdt import make_regressor

MIN_FEATURE_RATIO: Final[float] = 0.5
ModelName = Literal["equal", "icw", "ridge", "hgb", "gbdt"]


def make_labels(period_ret: pd.DataFrame) -> pd.Series:
    """宽表持有期收益 → 长表标签 (date, code)：截面百分位排名 − 0.5。"""
    y = period_ret.rank(axis=1, pct=True) - 0.5
    s = cast(pd.Series, y.stack())
    s.index.names = ["date", "code"]
    return s.rename("label")


def _valid_rows(x: pd.DataFrame) -> pd.Series:
    return x.notna().mean(axis=1) >= MIN_FEATURE_RATIO


class EqualWeightModel:
    """等权合成模型：各因子 Z-score 直接求均值。"""

    name: str = "equal"

    def fit(self, x: pd.DataFrame, y: pd.Series) -> Self:  # noqa: ARG002
        return self

    def predict(self, x: pd.DataFrame) -> pd.Series:
        return x.mean(axis=1).where(_valid_rows(x)).rename("score")

    def describe(self) -> dict[str, Any]:
        return {"weights": "equal"}


class ICWeightModel:
    """IC 加权模型：按训练窗口内各因子的平均 Rank IC 归一化加权。"""

    name: str = "icw"

    def __init__(self) -> None:
        self.weights_: pd.Series | None = None

    def fit(self, x: pd.DataFrame, y: pd.Series) -> Self:
        df = x.join(y.rename("__y__"), how="inner")
        ics_rows: dict[object, pd.Series] = {}
        for dt, grp in df.groupby(level="date"):
            ics_rows[dt] = grp.drop(columns="__y__").corrwith(grp["__y__"], method="spearman")
        ics = pd.DataFrame(ics_rows).T
        mean_ic = ics.mean().fillna(0.0)
        total = float(mean_ic.abs().sum())
        if total > 0.0:
            self.weights_ = mean_ic / total
        else:
            self.weights_ = pd.Series(1.0 / len(mean_ic), index=mean_ic.index, dtype=float)
        return self

    def predict(self, x: pd.DataFrame) -> pd.Series:
        if self.weights_ is None:
            raise RuntimeError("ICWeightModel 尚未 fit")
        w = self.weights_.reindex(x.columns).fillna(0.0)
        scored = pd.Series(x.fillna(0.0).to_numpy(dtype=float) @ w.to_numpy(dtype=float), index=x.index, name="score")
        return scored.where(_valid_rows(x))

    def describe(self) -> dict[str, Any]:
        if self.weights_ is None:
            return {"weights": {}}
        return {"weights": self.weights_.round(3).to_dict()}


class SklearnModel:
    """将 sklearn / LightGBM 回归器包装为 quant.contracts.Model 接口。"""

    def __init__(self, name: str, estimator: Any, *, fill_na: bool = True) -> None:
        self.name = name
        self.estimator = estimator
        self.fill_na = fill_na
        self.columns_: list[str] | None = None

    def fit(self, x: pd.DataFrame, y: pd.Series) -> Self:
        df = x.join(y.rename("__y__"), how="inner")
        feats_all = df.drop(columns="__y__")
        keep = _valid_rows(feats_all) & df["__y__"].notna()
        feats = feats_all.loc[keep]
        self.columns_ = [str(c) for c in feats.columns]
        x_arr = (feats.fillna(0.0) if self.fill_na else feats).to_numpy(dtype=float)
        y_arr = df.loc[keep, "__y__"].to_numpy(dtype=float)
        self.estimator.fit(x_arr, y_arr)
        return self

    def predict(self, x: pd.DataFrame) -> pd.Series:
        if self.columns_ is None:
            raise RuntimeError(f"SklearnModel({self.name}) 尚未 fit")
        feats = x[self.columns_]
        x_arr = (feats.fillna(0.0) if self.fill_na else feats).to_numpy(dtype=float)
        pred = pd.Series(self.estimator.predict(x_arr), index=x.index, name="score", dtype=float)
        return pred.where(_valid_rows(feats))

    def describe(self) -> dict[str, Any]:
        est = self.estimator
        if hasattr(est, "coef_") and self.columns_ is not None:
            return {"coef": dict(zip(self.columns_, np.round(est.coef_, 4).tolist(), strict=True))}
        return {"params": {k: v for k, v in est.get_params().items() if v is not None}}


def make_model(name: str, seed: int = 42) -> Model:
    """按名称构建截面打分模型（equal / icw / ridge / hgb / gbdt）。"""
    if name == "equal":
        return EqualWeightModel()
    if name == "icw":
        return ICWeightModel()
    if name == "ridge":
        return SklearnModel("ridge", Ridge(alpha=50.0), fill_na=True)
    if name == "hgb":
        est = HistGradientBoostingRegressor(
            max_iter=80,
            learning_rate=0.05,
            max_depth=3,
            min_samples_leaf=200,
            l2_regularization=10.0,
            early_stopping=False,  # K8: 显式关闭内置随机早停，避免大股票池（>10k 样本）泄漏
            random_state=seed,
        )
        return SklearnModel("hgb", est, fill_na=False)
    if name == "gbdt":
        return SklearnModel("gbdt", make_regressor(seed=seed), fill_na=False)
    raise ValueError(f"未知模型：{name!r}（可选 equal / icw / ridge / hgb / gbdt）")

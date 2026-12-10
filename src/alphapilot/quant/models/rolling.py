"""滚动训练（Walk-Forward）与模型版本记录（R14：LABEL_LAG = 2，严防前视泄漏）。"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Final

import pandas as pd

from alphapilot.quant.contracts import Model

LABEL_LAG: Final[int] = 2


@dataclass
class ModelVersion:
    """单次滚动重训的模型版本元数据。"""

    version: str
    fit_date: pd.Timestamp
    train_start: pd.Timestamp
    train_end: pd.Timestamp
    n_samples: int
    features: list[str]
    model: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["features"] = ",".join(self.features)
        return d


def training_dates(
    dates: pd.DatetimeIndex,
    as_of: pd.Timestamp | str,
    window: int,
    label_lag: int = LABEL_LAG,
) -> pd.DatetimeIndex:
    """返回 as_of 收盘时标签已完整实现的训练调仓日集合（R14）。"""
    i = int(dates.get_indexer(pd.DatetimeIndex([pd.Timestamp(as_of)]))[0])
    if i < 0:
        raise ValueError(f"{as_of} 不是调仓日")
    last = i - label_lag
    if last < 0:
        return pd.DatetimeIndex([])
    return dates[max(0, last - window + 1) : last + 1]


def training_set(
    x_long: pd.DataFrame,
    y_long: pd.Series,
    train_dates: pd.DatetimeIndex,
) -> tuple[pd.DataFrame, pd.Series]:
    """按训练日期切片长表特征与标签。"""
    d_x = x_long.index.get_level_values("date")
    d_y = y_long.index.get_level_values("date")
    return x_long.loc[d_x.isin(train_dates)], y_long.loc[d_y.isin(train_dates)]


class RollingTrainer:
    """逐期滚动训练器：严守 LABEL_LAG=2，避免未来标签泄漏。"""

    def __init__(
        self,
        model_factory: Callable[[], Model],
        window: int = 36,
        min_train: int = 12,
        retrain_every: int = 1,
        label_lag: int = LABEL_LAG,
    ) -> None:
        self.model_factory = model_factory
        self.window = window
        self.min_train = min_train
        self.retrain_every = retrain_every
        self.label_lag = label_lag
        self.versions: list[ModelVersion] = []
        self.model: Model | None = None

    def run(self, x_long: pd.DataFrame, y_long: pd.Series, dates: pd.DatetimeIndex) -> pd.DataFrame:
        """逐期重训并打分，返回宽表（index = 调仓日，columns = 股票代码）。"""
        scores: dict[pd.Timestamp, pd.Series] = {}
        last_fit: int | None = None
        by_date: dict[pd.Timestamp, pd.DataFrame] = {
            pd.Timestamp(str(dt)): grp for dt, grp in x_long.groupby(level="date")
        }
        for i, dt in enumerate(dates):
            tr = training_dates(dates, dt, self.window, self.label_lag)
            if len(tr) < self.min_train:
                continue
            if self.model is None or last_fit is None or (i - last_fit) >= self.retrain_every:
                x_tr, y_tr = training_set(x_long, y_long, tr)
                if len(y_tr) == 0:
                    continue
                self.model = self.model_factory().fit(x_tr, y_tr)
                last_fit = i
                describe_fn = getattr(self.model, "describe", None)
                detail = describe_fn() if callable(describe_fn) else {}
                self.versions.append(
                    ModelVersion(
                        version=f"v{len(self.versions) + 1:03d}",
                        fit_date=pd.Timestamp(dt),
                        train_start=pd.Timestamp(tr[0]),
                        train_end=pd.Timestamp(tr[-1]),
                        n_samples=len(y_tr),
                        features=[str(c) for c in x_tr.columns],
                        model=str(getattr(self.model, "name", "?")),
                        detail=detail,
                    )
                )
            x_d = by_date[pd.Timestamp(dt)].droplevel("date")
            scores[pd.Timestamp(dt)] = self.model.predict(x_d)
        codes = x_long.index.get_level_values("code").unique()
        return pd.DataFrame(scores).T.reindex(columns=codes)

    def versions_frame(self) -> pd.DataFrame:
        return pd.DataFrame([v.to_dict() for v in self.versions])

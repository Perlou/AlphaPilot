"""策略配置加载（迁移自 mini_quant/config.py）。"""

from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any

import yaml

DEFAULT_FACTORS: tuple[str, ...] = ("ep", "bp", "roe", "mom_12_1", "rev_1m", "lowvol", "lowturn", "size")


@dataclass(frozen=True)
class StrategyConfig:
    """多因子策略的全部可调参数。"""

    name: str = "mq_multifactor"
    # 因子层
    factors: tuple[str, ...] = DEFAULT_FACTORS
    neutralize: bool = True
    # 模型层
    model: str = "ridge"  # equal | icw | ridge | hgb
    train_window: int = 36
    min_train: int = 10
    retrain_every: int = 1
    # 组合层
    n_top: int = 20
    weighting: str = "equal"  # equal | inverse_vol
    max_weight: float = 0.10
    max_turnover: float = 0.5
    # 执行与成本
    capital: float = 1_000_000.0
    min_order_value: float = 3_000.0
    slippage: float = 0.001
    cost_multiplier: float = 1.0
    # 样本划分（默认 CLI 回测只使用 is_*；oos_* 仅在封存授权或研究对照中使用）
    is_start: str = "2020-01-01"
    is_end: str = "2022-12-31"
    oos_start: str | None = "2023-01-01"
    oos_end: str | None = "2024-12-31"
    seed: int = 42

    def with_(self, **kw: Any) -> "StrategyConfig":
        if "factors" in kw:
            kw["factors"] = tuple(kw["factors"])
        return replace(self, **kw)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["factors"] = list(self.factors)
        return data

    def model_key(self) -> tuple[Any, ...]:
        """决定预测分数的参数组合：组合层参数变化时可复用同一份分数。"""
        return (self.model, self.factors, self.neutralize, self.train_window, self.min_train, self.retrain_every)

    def short(self) -> str:
        return f"{self.model}|N{self.n_top}|{self.weighting}|TO{self.max_turnover:g}"


def load_config(path: str | Path | None = None, **overrides: Any) -> StrategyConfig:
    """从 YAML 文件加载策略配置，支持关键字覆盖；遇到未知字段直接报错。"""
    data: dict[str, Any] = {}
    if path is not None:
        cfg_path = Path(path)
        if not cfg_path.exists():
            raise FileNotFoundError(f"策略配置文件不存在：{cfg_path}")
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"策略配置文件必须是映射对象：{cfg_path}")
        data.update(loaded)
    known = {f.name for f in fields(StrategyConfig)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"配置文件含未知字段：{sorted(unknown)}")
    data.update(overrides)
    if "factors" in data:
        data["factors"] = tuple(data["factors"])
    return StrategyConfig(**data)

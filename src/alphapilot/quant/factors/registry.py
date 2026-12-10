"""因子注册表与上下文（显式实例注入，无全局单例与 import 副作用，K9）。"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

import numpy as np
import pandas as pd

from alphapilot.core.errors import PipelineError
from alphapilot.quant.contracts import FactorPanelLike
from alphapilot.quant.factors.builtin import BUILTIN_FACTORS, FACTOR_CATEGORY, FACTOR_LABELS, build_factors

FactorFn = Callable[["FactorContext"], pd.DataFrame]

_GENERAL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DSL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")


class DslCache:
    """单次运行的 DSL 表达式求值缓存（以 canonical_hash 为键）。"""

    def __init__(self) -> None:
        self._store: dict[str, pd.DataFrame] = {}

    def get_or_compute(self, key: str, fn: Callable[[], pd.DataFrame]) -> pd.DataFrame:
        if key not in self._store:
            self._store[key] = fn()
        return self._store[key]


@dataclass(frozen=True)
class FactorSpec:
    """单条已注册因子的规格描述（spec v1.3.1 统一用 kind 区分来源）。"""

    name: str
    fn: FactorFn
    category: str = ""
    description: str = ""
    source: str = ""
    kind: Literal["builtin", "python", "dsl"] = "python"
    expr: str | None = None
    canonical_hash: str | None = None
    lookback: int | None = None
    factor_id: int | None = None


class FactorContext:
    """因子函数的输入上下文：面板 + 调仓日 + 可选 DSL 缓存。"""

    def __init__(
        self,
        panel: FactorPanelLike,
        dates: pd.DatetimeIndex,
        *,
        dsl_cache: DslCache | None = None,
    ) -> None:
        self.panel = panel
        self.dates = pd.DatetimeIndex(dates)
        self.codes = panel.codes
        self.dsl_cache = dsl_cache if dsl_cache is not None else DslCache()
        self._pos = panel.dates.get_indexer(self.dates)
        if bool((self._pos < 0).any()):
            raise ValueError("调仓日必须是面板中的交易日")

    def require_lookback(self, lookback: int) -> None:
        """检查首个调仓日之前是否有足够的历史交易日预热（否则抛 PipelineError）。"""
        if len(self._pos) > 0 and int(self._pos[0]) < lookback:
            raise PipelineError(f"预热数据不足：首个调仓日前仅有 {int(self._pos[0])} 个交易日，需要 >= {lookback}")

    def at(self, df: pd.DataFrame, lag: int = 0) -> pd.DataFrame:
        """取每个调仓日往前 lag 个交易日的截面（只用过去数据，越界置 NaN）。"""
        idx = self._pos - lag
        out = df.iloc[np.clip(idx, 0, None)].set_axis(self.dates)
        return out.where(pd.Series(idx >= 0, index=self.dates), axis=0)

    @cached_property
    def builtin_raw(self) -> dict[str, pd.DataFrame]:
        return build_factors(self.panel, self.dates)


class FactorRegistry:
    """显式实例化的因子注册表（每次运行独立创建或 copy，不使用全局单例）。"""

    def __init__(self) -> None:
        self._specs: dict[str, FactorSpec] = {}

    def _validate_name(self, name: str, kind: Literal["builtin", "python", "dsl"]) -> None:
        if kind == "dsl":
            if not _DSL_NAME_RE.fullmatch(name or ""):
                raise ValueError(f"DSL 因子名不符合规范 ^[a-z][a-z0-9_]{{2,40}}$：{name!r}")
        elif not _GENERAL_NAME_RE.fullmatch(name or ""):
            raise ValueError(f"因子名只能包含字母、数字和下划线：{name!r}")

    def add(self, spec: FactorSpec, *, overwrite: bool = False) -> None:
        """注册一个已构造的 FactorSpec。"""
        self._validate_name(spec.name, spec.kind)
        if spec.name in self._specs and not overwrite:
            raise ValueError(f"因子 {spec.name!r} 已注册（来源：{self._specs[spec.name].source or '未知'}）")
        self._specs[spec.name] = spec

    def register(
        self,
        name: str,
        *,
        category: str = "",
        description: str = "",
        source: str = "",
        kind: Literal["builtin", "python", "dsl"] = "python",
        overwrite: bool = False,
    ) -> Callable[[FactorFn], FactorFn]:
        """装饰器：将函数注册为因子。"""
        self._validate_name(name, kind)

        def _deco(fn: FactorFn) -> FactorFn:
            self.add(
                FactorSpec(name=name, fn=fn, category=category, description=description, source=source, kind=kind),
                overwrite=overwrite,
            )
            return fn

        return _deco

    def unregister(self, name: str) -> None:
        self._specs.pop(name, None)

    def get(self, name: str) -> FactorSpec:
        if name not in self._specs:
            raise KeyError(f"未注册的因子：{name!r}，已注册：{self.names()}")
        return self._specs[name]

    def names(self) -> list[str]:
        return list(self._specs)

    def __contains__(self, name: str) -> bool:
        return name in self._specs

    def __len__(self) -> int:
        return len(self._specs)

    def copy(self) -> FactorRegistry:
        clone = FactorRegistry()
        clone._specs = dict(self._specs)
        return clone

    def table(self) -> pd.DataFrame:
        return pd.DataFrame(
            [[s.name, s.category, s.description, s.source, s.kind] for s in self._specs.values()],
            columns=["name", "category", "description", "source", "kind"],
        )

    def compute(self, name: str, ctx: FactorContext) -> pd.DataFrame:
        spec = self.get(name)
        if spec.lookback is not None and spec.lookback > 0:
            ctx.require_lookback(spec.lookback)
        out = spec.fn(ctx)
        if not isinstance(out, pd.DataFrame):
            raise TypeError(f"因子 {name} 必须返回 DataFrame，实际为 {type(out).__name__}")
        return out.reindex(index=ctx.dates, columns=ctx.codes).replace([np.inf, -np.inf], np.nan)


def _builtin_adapter(name: str) -> FactorFn:
    def _fn(ctx: FactorContext) -> pd.DataFrame:
        return ctx.builtin_raw[name]

    _fn.__name__ = f"builtin_{name}"
    return _fn


def _momentum_20(ctx: FactorContext) -> pd.DataFrame:
    px = ctx.panel.adj_close.ffill()
    return ctx.at(px, 1) / ctx.at(px, 21) - 1.0


def _volatility_20(ctx: FactorContext) -> pd.DataFrame:
    return -ctx.at(ctx.panel.daily_ret.rolling(20, min_periods=15).std())


def default_registry() -> FactorRegistry:
    """构造全新注册表实例，注册 8 个内置因子及 mom_20、vol_20（无全局副作用）。"""
    reg = FactorRegistry()
    for name in BUILTIN_FACTORS:
        reg.add(
            FactorSpec(
                name=name,
                fn=_builtin_adapter(name),
                category=FACTOR_CATEGORY[name],
                description=FACTOR_LABELS[name],
                source="Phase 7 build_factors",
                kind="builtin",
            )
        )
    reg.add(
        FactorSpec(
            name="mom_20",
            fn=_momentum_20,
            category="动量",
            description="20 日动量（跳过最近 1 日）",
            source="Phase 14",
            kind="builtin",
        )
    )
    reg.add(
        FactorSpec(
            name="vol_20",
            fn=_volatility_20,
            category="低波",
            description="20 日低波动（取负号）",
            source="Phase 14",
            kind="builtin",
        )
    )
    return reg

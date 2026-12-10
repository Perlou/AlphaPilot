"""将已批准的 DSL 表达式编译并桥接进 FactorRegistry（quant-core.md §6.3）。"""

from collections.abc import Iterable
from dataclasses import dataclass

import pandas as pd

from alphapilot.quant.dsl.canonical import CANON_VERSION, canonical_form
from alphapilot.quant.dsl.evaluate import evaluate
from alphapilot.quant.dsl.fields import daily_fields
from alphapilot.quant.dsl.grammar import validate
from alphapilot.quant.factors.registry import FactorContext, FactorRegistry, FactorSpec


@dataclass(frozen=True)
class DslFactorRow:
    """外部传入的已批准 DSL 因子记录（内核不读 DB，由调用方传入）。"""

    name: str
    expr: str
    canonical_hash: str
    canonical_version: int = CANON_VERSION
    family: str = ""
    description: str = ""
    factor_id: int | None = None


def compile_to_factor(
    expr: str,
    *,
    name: str,
    family: str = "",
    description: str = "",
    factor_id: int | None = None,
    expected_hash: str | None = None,
) -> FactorSpec:
    """将 DSL 表达式编译为可注册到 FactorRegistry 的 FactorSpec。"""
    info = validate(expr)
    form = canonical_form(expr)
    if expected_hash is not None and form.hash != expected_hash:
        raise ValueError(f"DSL 因子 {name!r} 的 canonical_hash 不一致：期望 {expected_hash}，实际 {form.hash}")

    def _fn(ctx: FactorContext) -> pd.DataFrame:
        full = ctx.dsl_cache.get_or_compute(form.hash, lambda: evaluate(expr, daily_fields(ctx.panel)))
        return ctx.at(full, 0)

    return FactorSpec(
        name=name,
        fn=_fn,
        category=family,
        description=description,
        source=f"dsl:{form.hash[:12]}",
        kind="dsl",
        expr=info.expr,
        canonical_hash=form.hash,
        lookback=info.lookback,
        factor_id=factor_id,
    )


def register_dsl_factors(registry: FactorRegistry, items: Iterable[DslFactorRow]) -> None:
    """批量将 DSL 因子编译并注册到指定 FactorRegistry（禁止覆盖内置因子）。"""
    for item in items:
        spec = compile_to_factor(
            item.expr,
            name=item.name,
            family=item.family,
            description=item.description,
            factor_id=item.factor_id,
            expected_hash=item.canonical_hash if item.canonical_version == CANON_VERSION else None,
        )
        registry.add(spec, overwrite=False)

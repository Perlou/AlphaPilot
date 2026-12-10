"""因子子包：PIT 财报对齐、内置因子、截面预处理、注册表与因子引擎。"""

from alphapilot.quant.factors.builtin import BUILTIN_FACTORS, FACTOR_CATEGORY, FACTOR_LABELS, build_factors
from alphapilot.quant.factors.diagnostics import diagnose, ic_series, ic_table
from alphapilot.quant.factors.engine import RegistryFactorEngine
from alphapilot.quant.factors.pit import add_fin_derived, pit_merge, report_deadline
from alphapilot.quant.factors.preprocess import (
    neutralize,
    preprocess,
    preprocess_all,
    preprocess_cross_section,
    preprocess_panel,
    winsorize_mad,
    zscore,
)
from alphapilot.quant.factors.registry import (
    DslCache,
    FactorContext,
    FactorFn,
    FactorRegistry,
    FactorSpec,
    default_registry,
)

__all__ = [
    "BUILTIN_FACTORS",
    "FACTOR_CATEGORY",
    "FACTOR_LABELS",
    "DslCache",
    "FactorContext",
    "FactorFn",
    "FactorRegistry",
    "FactorSpec",
    "RegistryFactorEngine",
    "add_fin_derived",
    "build_factors",
    "default_registry",
    "diagnose",
    "ic_series",
    "ic_table",
    "neutralize",
    "pit_merge",
    "preprocess",
    "preprocess_all",
    "preprocess_cross_section",
    "preprocess_panel",
    "report_deadline",
    "winsorize_mad",
    "zscore",
]

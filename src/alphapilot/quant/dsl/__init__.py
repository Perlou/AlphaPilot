"""因子 DSL 子包：AST 校验、安全求值、前视扫描、规范化哈希与注册表编译。"""

from alphapilot.quant.dsl.canonical import (
    CANON_VERSION,
    CanonicalForm,
    Node,
    canonical_form,
    canonical_hash,
    canonicalize,
    parse,
    to_expr,
    to_sexpr,
)
from alphapilot.quant.dsl.compile import DslFactorRow, compile_to_factor, register_dsl_factors
from alphapilot.quant.dsl.evaluate import evaluate, factor_ic
from alphapilot.quant.dsl.fields import daily_fields
from alphapilot.quant.dsl.grammar import (
    FIELDS,
    FUNCS,
    MAX_DEPTH,
    MAX_LEN,
    MAX_NODES,
    MAX_WINDOW,
    DSLError,
    ExprInfo,
    validate,
)
from alphapilot.quant.dsl.lookahead import LookaheadResult, lookahead_scan, lookahead_test

__all__ = [
    "CANON_VERSION",
    "FIELDS",
    "FUNCS",
    "MAX_DEPTH",
    "MAX_LEN",
    "MAX_NODES",
    "MAX_WINDOW",
    "CanonicalForm",
    "DSLError",
    "DslFactorRow",
    "ExprInfo",
    "LookaheadResult",
    "Node",
    "canonical_form",
    "canonical_hash",
    "canonicalize",
    "compile_to_factor",
    "daily_fields",
    "evaluate",
    "factor_ic",
    "lookahead_scan",
    "lookahead_test",
    "parse",
    "register_dsl_factors",
    "to_expr",
    "to_sexpr",
    "validate",
]

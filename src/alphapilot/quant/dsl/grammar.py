"""安全因子表达式 DSL 语法解析与白名单校验（迁移自 phase-10 factor_dsl.py）。"""

import ast
from dataclasses import dataclass
from typing import Final

from alphapilot.quant.alt.panel_align import ALT_DSL_FIELDS

BASE_FIELDS: Final[tuple[str, ...]] = ("open", "high", "low", "close", "volume", "amount", "turnover", "vwap", "ret")
FIELDS: Final[tuple[str, ...]] = (*BASE_FIELDS, *ALT_DSL_FIELDS)
FIELD_SET: Final[frozenset[str]] = frozenset(FIELDS)
MAX_WINDOW: Final[int] = 250
MAX_NODES: Final[int] = 60
MAX_DEPTH: Final[int] = 10
MAX_LEN: Final[int] = 400

# 函数名 → (序列参数个数, 是否带窗口参数)
FUNCS: Final[dict[str, tuple[int, bool]]] = {
    "rank": (1, False),
    "zscore": (1, False),
    "abs": (1, False),
    "log": (1, False),
    "sign": (1, False),
    "delay": (1, True),
    "delta": (1, True),
    "ts_mean": (1, True),
    "ts_std": (1, True),
    "ts_sum": (1, True),
    "ts_max": (1, True),
    "ts_min": (1, True),
    "ts_rank": (1, True),
    "corr": (2, True),
}

BINOPS: Final[dict[type[ast.operator], str]] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
}


class DSLError(ValueError):
    """表达式不合法（语法、白名单、超限或未来函数）。"""


@dataclass(frozen=True)
class ExprInfo:
    """校验后的表达式元信息（lookback 为递归累加窗口深度）。"""

    expr: str
    fields: frozenset[str]
    funcs: frozenset[str]
    lookback: int
    n_nodes: int


def parse_window(node: ast.AST) -> int:
    """校验时序算子窗口参数：必须是 1..MAX_WINDOW 的正整数常量（负数视为未来函数拒绝）。"""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        raise DSLError("窗口为负数：负偏移 = 读取未来数据（未来函数），禁止")
    if not isinstance(node, ast.Constant) or isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
        raise DSLError("窗口参数必须是整数常量")
    val = node.value
    if float(val) != int(val):
        raise DSLError(f"窗口必须是整数，得到 {val}")
    win = int(val)
    if win < 1:
        raise DSLError(f"窗口必须 >= 1，得到 {win}")
    if win > MAX_WINDOW:
        raise DSLError(f"窗口 {win} 超过上限 {MAX_WINDOW}")
    return win


def validate(expr: str) -> ExprInfo:  # noqa: PLR0915
    """解析并执行 AST 白名单校验；不合法时抛出 DSLError。"""
    if not isinstance(expr, str) or not expr.strip():
        raise DSLError("表达式为空")
    cleaned = expr.strip()
    if len(cleaned) > MAX_LEN:
        raise DSLError(f"表达式过长（{len(cleaned)} > {MAX_LEN}）")
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError as exc:
        raise DSLError(f"语法错误：{exc.msg}") from None

    fields: set[str] = set()
    funcs: set[str] = set()
    count = [0]

    def _visit(node: ast.AST, depth: int) -> int:  # noqa: PLR0911, PLR0912
        count[0] += 1
        if count[0] > MAX_NODES:
            raise DSLError(f"表达式节点数超过 {MAX_NODES}")
        if depth > MAX_DEPTH:
            raise DSLError(f"嵌套深度超过 {MAX_DEPTH}")
        if isinstance(node, ast.Expression):
            return _visit(node.body, depth + 1)
        if isinstance(node, ast.BinOp):
            if type(node.op) not in BINOPS:
                raise DSLError(f"不允许的运算符：{type(node.op).__name__}")
            return max(_visit(node.left, depth + 1), _visit(node.right, depth + 1))
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, ast.USub):
                raise DSLError(f"不允许的一元运算：{type(node.op).__name__}")
            return _visit(node.operand, depth + 1)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise DSLError(f"只允许数值常量，得到 {node.value!r}")
            return 0
        if isinstance(node, ast.Name):
            if node.id not in FIELD_SET:
                raise DSLError(f"未知字段：{node.id}（可用：{', '.join(FIELDS)}）")
            fields.add(node.id)
            return 0
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise DSLError("只允许直接调用白名单函数（禁止属性访问与方法调用）")
            name = node.func.id
            if name not in FUNCS:
                raise DSLError(f"未知函数：{name}")
            if node.keywords:
                raise DSLError("不允许关键字参数")
            n_series, has_win = FUNCS[name]
            expect = n_series + int(has_win)
            if len(node.args) != expect or any(isinstance(a, ast.Starred) for a in node.args):
                raise DSLError(f"{name} 需要 {expect} 个参数，得到 {len(node.args)} 个")
            funcs.add(name)
            inner = max(_visit(a, depth + 1) for a in node.args[:n_series])
            if has_win:
                count[0] += 1
                return inner + parse_window(node.args[-1])
            return inner
        raise DSLError(f"不允许的语法：{type(node).__name__}")

    lookback = _visit(tree, 0)
    if not fields:
        raise DSLError("表达式没有引用任何字段")
    return ExprInfo(cleaned, frozenset(fields), frozenset(funcs), lookback, count[0])

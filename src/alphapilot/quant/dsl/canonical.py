"""因子 DSL AST 规范化与 canonical_hash（规则 C1–C11，quant-core.md §6.2）。"""

from __future__ import annotations

import ast
import hashlib
import math
from dataclasses import dataclass
from typing import Final

from alphapilot.quant.dsl.grammar import BINOPS, FUNCS, MAX_WINDOW, DSLError, parse_window, validate

CANON_VERSION: Final[int] = 1
_WINDOW1_ID: Final[frozenset[str]] = frozenset({"ts_mean", "ts_sum", "ts_max", "ts_min"})


@dataclass(frozen=True)
class Node:
    """规范化用内部 AST 节点。"""

    op: str  # "field" | "const" | "add" | "mul" | "div" | "neg" | 函数名
    args: tuple[Node, ...] = ()
    value: float | str | int | None = None


@dataclass(frozen=True)
class CanonicalForm:
    """表达式的规范化结果。"""

    expr: str
    sexpr: str
    hash: str
    version: int = CANON_VERSION


def _norm_float(val: float) -> float:
    f = float(val)
    if f == 0.0:
        return 0.0  # C1: -0.0 -> 0.0
    return f


def _const(val: float) -> Node:
    return Node("const", value=_norm_float(val))


def parse(expr: str) -> Node:
    """校验并将 DSL 字符串转为内部 Node 树。"""
    info = validate(expr)
    tree = ast.parse(info.expr, mode="eval")

    def _convert(node: ast.AST) -> Node:  # noqa: PLR0911
        if isinstance(node, ast.Expression):
            return _convert(node.body)
        if isinstance(node, ast.Name):
            return Node("field", value=node.id)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return _const(float(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return Node("neg", args=(_convert(node.operand),))
        if isinstance(node, ast.BinOp):
            op = BINOPS[type(node.op)]
            left, right = _convert(node.left), _convert(node.right)
            if op == "+":
                return Node("add", args=(left, right))
            if op == "-":
                # C2: a - b -> add(a, neg(b))
                return Node("add", args=(left, Node("neg", args=(right,))))
            if op == "*":
                return Node("mul", args=(left, right))
            return Node("div", args=(left, right))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            n_series, has_win = FUNCS[name]
            args = tuple(_convert(a) for a in node.args[:n_series])
            win = parse_window(node.args[-1]) if has_win else None
            return Node(name, args=args, value=win)
        raise DSLError(f"无法转换的 AST 节点：{type(node).__name__}")

    return _convert(tree)


def to_sexpr(node: Node) -> str:
    """确定性 S-expression 序列化。"""
    if node.op == "field":
        return f"(field {node.value})"
    if node.op == "const":
        assert isinstance(node.value, (int, float))  # noqa: S101
        return f"(const {_norm_float(float(node.value))!r})"
    parts = [node.op, *(to_sexpr(a) for a in node.args)]
    if node.value is not None:
        parts.append(str(node.value))
    return "(" + " ".join(parts) + ")"


def to_expr(node: Node) -> str:  # noqa: PLR0911
    """将内部 Node 树还原为可读 DSL 表达式字符串。"""
    if node.op == "field":
        return str(node.value)
    if node.op == "const":
        assert isinstance(node.value, (int, float))  # noqa: S101
        return repr(_norm_float(float(node.value)))
    if node.op == "neg":
        return f"(-({to_expr(node.args[0])}))"
    if node.op == "add":
        return "(" + " + ".join(to_expr(a) for a in node.args) + ")"
    if node.op == "mul":
        return "(" + " * ".join(to_expr(a) for a in node.args) + ")"
    if node.op == "div":
        return f"({to_expr(node.args[0])} / {to_expr(node.args[1])})"
    arg_strs = [to_expr(a) for a in node.args]
    if node.value is not None:
        arg_strs.append(str(node.value))
    return f"{node.op}({', '.join(arg_strs)})"


def _canon_neg(arg: Node) -> Node:
    # C2: neg(neg(x)) -> x; neg(const c) -> const(-c)
    if arg.op == "neg":
        return arg.args[0]
    if arg.op == "const" and isinstance(arg.value, (int, float)):
        return _const(-float(arg.value))
    return Node("neg", args=(arg,))


def _canon_add(args: tuple[Node, ...]) -> Node:
    # C3: 展平、合并常数、排序; C5: add(x, 0) -> x
    flat: list[Node] = []
    const_sum = 0.0
    has_const = False
    for a in args:
        if a.op == "add":
            flat.extend(a.args)
        else:
            flat.append(a)
    non_const: list[Node] = []
    for item in flat:
        if item.op == "const" and isinstance(item.value, (int, float)):
            const_sum += float(item.value)
            has_const = True
        else:
            non_const.append(item)
    const_sum = _norm_float(const_sum)
    if not non_const:
        return _const(const_sum)
    if has_const and const_sum != 0.0:
        non_const.append(_const(const_sum))
    if len(non_const) == 1:
        return non_const[0]
    non_const.sort(key=to_sexpr)
    return Node("add", args=tuple(non_const))


def _canon_mul(args: tuple[Node, ...]) -> Node:
    # C3: 展平、合并常数、排序; C4: 提取负号; C5: mul(x, 1) -> x（不做 x*0 -> 0）
    flat: list[Node] = []
    for a in args:
        if a.op == "mul":
            flat.extend(a.args)
        else:
            flat.append(a)

    sign = 1
    const_prod = 1.0
    has_const = False
    non_const: list[Node] = []
    for item in flat:
        cur = item
        while cur.op == "neg":
            sign = -sign
            cur = cur.args[0]
        if cur.op == "const" and isinstance(cur.value, (int, float)):
            c = float(cur.value)
            if c < 0.0:
                sign = -sign
                c = -c
            const_prod *= c
            has_const = True
        else:
            non_const.append(cur)

    const_prod = _norm_float(const_prod)
    if not non_const:
        return _const(sign * const_prod)

    if has_const and const_prod != 1.0:
        non_const.append(_const(const_prod))

    if len(non_const) == 1:
        res = non_const[0]
    else:
        non_const.sort(key=to_sexpr)
        res = Node("mul", args=tuple(non_const))

    return _canon_neg(res) if sign < 0 else res


def _canon_div(left: Node, right: Node) -> Node:
    # C4: 负号提取到外层; C1: 常量折叠; C5: div(x, const c!=0) -> mul(1/c, x)
    sign = 1
    a, b = left, right
    while a.op == "neg":
        sign = -sign
        a = a.args[0]
    while b.op == "neg":
        sign = -sign
        b = b.args[0]

    if b.op == "const" and isinstance(b.value, (int, float)):
        c = float(b.value)
        if c < 0.0:
            sign = -sign
            c = -c
        if c != 0.0 and math.isfinite(1.0 / c):
            if a.op == "const" and isinstance(a.value, (int, float)):
                return _const(sign * float(a.value) / c)
            res = _canon_mul((_const(1.0 / c), a))
            return _canon_neg(res) if sign < 0 else res

    res = Node("div", args=(a, b))
    return _canon_neg(res) if sign < 0 else res


def _strip_pos_affine(node: Node) -> Node:
    """剥离最外层的正仿射变换：mul(c>0, x)、add(c, x) 与 neg(mul(c>0, x))（用于 C9 与 C11）。"""
    cur = node
    while True:
        if cur.op == "add":
            rest = [a for a in cur.args if a.op != "const"]
            if len(rest) == 1:
                cur = rest[0]
                continue
            if len(rest) > 1 and len(rest) < len(cur.args):
                cur = _canon_add(tuple(rest))
                continue
        if cur.op == "mul":
            pos_consts = [
                a for a in cur.args if a.op == "const" and isinstance(a.value, (int, float)) and float(a.value) > 0.0
            ]
            if pos_consts:
                rest = [a for a in cur.args if a not in pos_consts]
                if len(rest) == 1:
                    cur = rest[0]
                    continue
                if len(rest) > 1:
                    cur = _canon_mul(tuple(rest))
                    continue
        if cur.op == "neg":
            inner = cur.args[0]
            stripped_inner = _strip_pos_affine(inner)
            if stripped_inner != inner:
                cur = _canon_neg(stripped_inner)
                continue
        break
    return cur


def _step(node: Node) -> Node:  # noqa: PLR0911, PLR0912
    if node.op in ("field", "const"):
        return node

    args = tuple(_step(a) for a in node.args)
    op = node.op

    if op == "neg":
        return _canon_neg(args[0])
    if op == "add":
        return _canon_add(args)
    if op == "mul":
        return _canon_mul(args)
    if op == "div":
        return _canon_div(args[0], args[1])

    # C6: delta(x, n) -> add(x, neg(delay(x, n))); delay(delay(x, a), b) -> delay(x, a+b)
    if op == "delta":
        x = args[0]
        win = node.value
        return _canon_add((x, _canon_neg(Node("delay", args=(x,), value=win))))
    if op == "delay" and args[0].op == "delay":
        w1, w2 = args[0].value, node.value
        if isinstance(w1, int) and isinstance(w2, int) and w1 + w2 <= MAX_WINDOW:
            return Node("delay", args=args[0].args, value=w1 + w2)

    # C7: corr(x, y, n) 对称
    if op == "corr":
        a, b = args[0], args[1]
        ordered = (a, b) if to_sexpr(a) <= to_sexpr(b) else (b, a)
        return Node("corr", args=ordered, value=node.value)

    # 规则 C8：幂等与奇偶性
    if op == "abs":
        inner = args[0]
        if inner.op in ("abs", "neg"):
            return _step(Node("abs", args=(inner.args[0],)))
        if inner.op == "const" and isinstance(inner.value, (int, float)):
            return _const(abs(float(inner.value)))
        return Node("abs", args=(inner,))
    if op == "sign":
        inner = args[0]
        if inner.op == "neg":
            return _canon_neg(Node("sign", args=(inner.args[0],)))
        if inner.op == "const" and isinstance(inner.value, (int, float)):
            v = float(inner.value)
            return _const(1.0 if v > 0 else (-1.0 if v < 0 else 0.0))
        return Node("sign", args=(inner,))

    # C8 + C9: rank / zscore 截面单调正仿射不变
    if op in ("rank", "zscore"):
        inner = _strip_pos_affine(args[0])
        if op == "rank" and inner.op == "rank":
            return inner
        if op == "zscore" and inner.op == "zscore":
            return inner
        return Node(op, args=(inner,))

    # C10: 窗口为 1 的恒等时序算子
    if op in _WINDOW1_ID and node.value == 1:
        return args[0]

    return Node(op, args=args, value=node.value)


def canonicalize(node: Node, *, strip_top_affine: bool = True) -> Node:
    """自底向上反复应用 C1–C10 直到不动点，并可选应用 C11 顶层正仿射剥离。"""
    cur = node
    for _ in range(32):
        nxt = _step(cur)
        if strip_top_affine:
            nxt = _strip_pos_affine(nxt)
        if nxt == cur:
            break
        cur = nxt
    return cur


def canonical_form(expr: str) -> CanonicalForm:
    """计算表达式的规范化表示与 sha256 哈希。"""
    canon = canonicalize(parse(expr), strip_top_affine=True)
    sexpr = to_sexpr(canon)
    digest = hashlib.sha256(f"apdsl:v{CANON_VERSION}:{sexpr}".encode()).hexdigest()
    return CanonicalForm(expr=to_expr(canon), sexpr=sexpr, hash=digest, version=CANON_VERSION)


def canonical_hash(expr: str) -> str:
    """返回表达式的 canonical_hash（十六进制 sha256）。"""
    return canonical_form(expr).hash

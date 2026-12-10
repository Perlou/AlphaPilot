"""因子 DSL 安全求值与因子 IC 计算（迁移自 factor_dsl.py；默认 strict_inf=True，修复 K10）。"""

import ast
from collections.abc import Mapping

import numpy as np
import pandas as pd

from alphapilot.quant.dsl.grammar import BINOPS, FUNCS, DSLError, parse_window, validate
from alphapilot.quant.stats.ic import rank_ic_series

EvalVal = pd.DataFrame | float


def _clean_inf(val: EvalVal) -> EvalVal:
    if isinstance(val, pd.DataFrame):
        return val.replace([np.inf, -np.inf], np.nan)
    return float("nan") if not np.isfinite(val) else val


def _apply_func(name: str, series_args: list[pd.DataFrame], window: int | None) -> pd.DataFrame:  # noqa: PLR0911, PLR0912
    x = series_args[0]
    if name == "rank":
        return x.rank(axis=1, pct=True)
    if name == "zscore":
        mean = x.mean(axis=1)
        std = x.std(axis=1).replace(0.0, np.nan)
        return x.sub(mean, axis=0).div(std, axis=0)
    if name == "abs":
        return x.abs()
    if name == "log":
        pos = x.where(x > 0)
        return pd.DataFrame(np.log(pos.to_numpy(dtype=float)), index=x.index, columns=x.columns)
    if name == "sign":
        return pd.DataFrame(np.sign(x.to_numpy(dtype=float)), index=x.index, columns=x.columns)
    if window is None:
        raise DSLError(f"{name} 缺少窗口参数")
    if name == "delay":
        return x.shift(window)
    if name == "delta":
        return x - x.shift(window)
    if name == "ts_mean":
        return x.rolling(window, min_periods=window).mean()
    if name == "ts_std":
        return x.rolling(window, min_periods=window).std()
    if name == "ts_sum":
        return x.rolling(window, min_periods=window).sum()
    if name == "ts_max":
        return x.rolling(window, min_periods=window).max()
    if name == "ts_min":
        return x.rolling(window, min_periods=window).min()
    if name == "ts_rank":
        return x.rolling(window, min_periods=window).rank(pct=True)
    if name == "corr":
        y = series_args[1]
        return x.rolling(window, min_periods=window).corr(y)
    raise DSLError(f"未知函数：{name}")


def evaluate(
    expr: str,
    data: Mapping[str, pd.DataFrame],
    *,
    strict_inf: bool = True,
) -> pd.DataFrame:
    """校验并在宽表上安全求值，返回 index=日期、columns=股票的因子宽表。

    strict_inf=True（默认，修复 K10）：每次除法后立即把 ±inf 转为 NaN，避免进入 rank/zscore；
    strict_inf=False：复现 qtc 仅在最终结果替换 ±inf 的行为（供 golden 对拍使用）。
    """
    info = validate(expr)
    tree = ast.parse(info.expr, mode="eval")

    def _ev(node: ast.AST) -> EvalVal:  # noqa: PLR0911
        if isinstance(node, ast.Expression):
            return _ev(node.body)
        if isinstance(node, ast.BinOp):
            left = _ev(node.left)
            right = _ev(node.right)
            op = BINOPS[type(node.op)]
            if op == "+":
                return left + right
            if op == "-":
                return left - right
            if op == "*":
                return left * right
            with np.errstate(divide="ignore", invalid="ignore"):
                res: EvalVal = left / right
            return _clean_inf(res) if strict_inf else res
        if isinstance(node, ast.UnaryOp):
            return -_ev(node.operand)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in data:
                raise DSLError(f"输入数据缺少字段：{node.id}")
            return data[node.id]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            n_series, has_win = FUNCS[name]
            evaluated = [_ev(arg) for arg in node.args[:n_series]]
            if not all(isinstance(v, pd.DataFrame) for v in evaluated):
                raise DSLError(f"{name} 的序列参数必须是字段表达式，不能是常量")
            df_args = [v for v in evaluated if isinstance(v, pd.DataFrame)]
            win = parse_window(node.args[-1]) if has_win else None
            return _apply_func(name, df_args, win)
        raise DSLError(f"无法求值的节点：{type(node).__name__}")

    out = _ev(tree)
    if not isinstance(out, pd.DataFrame):
        raise DSLError("表达式结果必须是因子宽表（不能是单个常量）")
    return out.replace([np.inf, -np.inf], np.nan)


def factor_ic(
    expr: str,
    data: Mapping[str, pd.DataFrame],
    dates: pd.DatetimeIndex,
    fwd: pd.DataFrame,
    mask: pd.DataFrame | None = None,
    *,
    min_obs: int = 20,
    strict_inf: bool = True,
) -> pd.Series:
    """表达式 → 在信号日取值 → (可交易过滤) → 与未来收益的逐期 Rank IC。"""
    f = evaluate(expr, data, strict_inf=strict_inf).reindex(dates)
    if mask is not None:
        aligned_mask = mask.reindex(index=dates, columns=f.columns).fillna(False).astype(bool)
        f = f.where(aligned_mask)
    return rank_ic_series(f, fwd.reindex(dates), method="rank", min_obs=min_obs)

"""前视偏差检测：单切点 lookahead_test 与多切点扫描 lookahead_scan（quant-core.md §6.1）。"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

from alphapilot.quant.dsl.evaluate import evaluate
from alphapilot.quant.dsl.grammar import validate


@dataclass(frozen=True)
class LookaheadResult:
    """多切点前视扫描结果。"""

    ok: bool
    cuts: tuple[pd.Timestamp, ...]
    failed_cuts: tuple[pd.Timestamp, ...]


def lookahead_test(
    expr_or_fn: str | Callable[[Mapping[str, pd.DataFrame]], pd.DataFrame],
    data: Mapping[str, pd.DataFrame],
    cut: pd.Timestamp,
    *,
    n_check: int = 20,
    strict_inf: bool = True,
) -> bool:
    """比较全量计算与截断至 cut 计算在 cut 前最后 n_check 天的结果是否一致。"""
    calc: Callable[[Mapping[str, pd.DataFrame]], pd.DataFrame]
    if isinstance(expr_or_fn, str):
        expr = expr_or_fn
        calc = lambda d: evaluate(expr, d, strict_inf=strict_inf)  # noqa: E731
    else:
        calc = expr_or_fn

    full = calc(data)
    trunc = calc({k: v.loc[:cut] for k, v in data.items()})
    a = full.loc[:cut].iloc[-n_check:]
    b = trunc.iloc[-n_check:]
    if a.shape != b.shape:
        return False
    return bool(np.allclose(a.to_numpy(dtype=float), b.to_numpy(dtype=float), equal_nan=True))


def lookahead_scan(
    expr: str,
    data: Mapping[str, pd.DataFrame],
    cuts: Sequence[pd.Timestamp],
    *,
    n_check: int = 20,
    strict_inf: bool = True,
) -> LookaheadResult:
    """在多个切点执行前视检测（对 DSL 表达式只切片 [cut - lookback - n_check : cut] 加速）。"""
    info = validate(expr)
    full = evaluate(expr, data, strict_inf=strict_inf)
    sample_df = next(iter(data.values()))
    cal = pd.DatetimeIndex(sample_df.index)

    checked: list[pd.Timestamp] = []
    failed: list[pd.Timestamp] = []
    for raw_cut in cuts:
        cut = pd.Timestamp(raw_cut)
        checked.append(cut)
        pos = int(cal.searchsorted(cut, side="right")) - 1
        if pos < 0:
            continue
        start_pos = max(0, pos - info.lookback - n_check - 2)
        trunc_data = {k: v.iloc[start_pos : pos + 1] for k, v in data.items()}
        trunc = evaluate(expr, trunc_data, strict_inf=strict_inf)
        a = full.iloc[max(0, pos + 1 - n_check) : pos + 1]
        b = trunc.iloc[-len(a) :]
        if a.shape != b.shape or not bool(
            np.allclose(a.to_numpy(dtype=float), b.to_numpy(dtype=float), equal_nan=True)
        ):
            failed.append(cut)

    return LookaheadResult(ok=len(failed) == 0, cuts=tuple(checked), failed_cuts=tuple(failed))

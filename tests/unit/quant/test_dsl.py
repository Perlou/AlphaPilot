"""测试 quant.dsl：AST 白名单、strict_inf（K10）、前视扫描与 canonical_hash C1–C11（含 hypothesis 等价性）。"""

from collections.abc import Mapping

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from alphapilot.quant.dsl import (
    DSLError,
    canonical_form,
    canonical_hash,
    canonicalize,
    evaluate,
    lookahead_scan,
    lookahead_test,
    parse,
    to_expr,
    validate,
)


def _mini_data(n_days: int = 80, n_stocks: int = 12) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(123)
    dates = pd.bdate_range("2023-01-03", periods=n_days)
    cols = [f"S{i:02d}" for i in range(n_stocks)]
    ret = pd.DataFrame(rng.normal(0.0, 0.02, (n_days, n_stocks)), index=dates, columns=cols)
    close = 20.0 * (1.0 + ret).cumprod()
    open_ = close * (1.0 + rng.normal(0.0, 0.005, (n_days, n_stocks)))
    high = pd.DataFrame(
        np.maximum(open_.to_numpy(), close.to_numpy()) * (1.0 + rng.uniform(0.002, 0.02, (n_days, n_stocks))),
        index=dates,
        columns=cols,
    )
    low = pd.DataFrame(
        np.minimum(open_.to_numpy(), close.to_numpy()) * (1.0 - rng.uniform(0.002, 0.02, (n_days, n_stocks))),
        index=dates,
        columns=cols,
    )
    volume = pd.DataFrame(rng.uniform(1e5, 5e6, (n_days, n_stocks)), index=dates, columns=cols)
    amount = volume * close
    turnover = volume / 1e8
    vwap = amount / volume
    return {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "amount": amount,
        "turnover": turnover,
        "vwap": vwap,
        "ret": ret,
    }


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "delay(close, -1)",
        "delay(close, 0)",
        "delay(close, 251)",
        "close.shift(-1)",
        "close[0]",
        "__import__('os').system('echo hi')",
        "rank(x=close)",
        "1 + 2",
        "unknown_field + close",
        "ts_mean(close, 5.5)",
    ],
)
def test_validate_rejects_unsafe_or_lookahead_expressions(bad_expr: str) -> None:
    with pytest.raises(DSLError):
        validate(bad_expr)


def test_validate_computes_additive_lookback_depth() -> None:
    info = validate("ts_mean(ts_std(ret, 20), 60) + delay(close, 5)")
    assert info.lookback == 80
    assert info.fields == frozenset({"ret", "close"})
    assert info.funcs == frozenset({"ts_mean", "ts_std", "delay"})


def test_strict_inf_cleans_intermediate_division_by_zero() -> None:
    data = _mini_data(15, 5)
    data["volume"].iloc[-1, 0] = 0.0
    expr = "rank(close / volume)"
    strict = evaluate(expr, data, strict_inf=True)
    legacy = evaluate(expr, data, strict_inf=False)
    assert pd.isna(strict.iloc[-1, 0])
    assert legacy.iloc[-1, 0] == pytest.approx(1.0)


def test_lookahead_test_and_scan_detect_cheating() -> None:
    data = _mini_data(90, 10)
    cut = data["close"].index[60]
    assert lookahead_test("-ts_std(ret, 10)", data, cut, n_check=15) is True

    # 手写偷看未来函数应被拦截
    def cheat(d: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
        return d["close"].shift(-1)

    assert lookahead_test(cheat, data, cut, n_check=15) is False

    cuts = [data["close"].index[30], data["close"].index[55], data["close"].index[80]]
    res = lookahead_scan("rank(ts_mean(ret, 5)) - rank(ts_std(ret, 10))", data, cuts, n_check=10)
    assert res.ok is True
    assert len(res.cuts) == 3
    assert res.failed_cuts == ()


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("2 * 3 * close", "6.0 * close"),  # C1
        ("close - open", "-open + close"),  # C2
        ("(close + open) + vwap", "vwap + (open + close)"),  # C3
        ("-close / volume", "-(close / volume)"),  # C4
        ("close / 2", "0.5 * close"),  # C5
        ("close - delay(close, 5)", "delta(close, 5)"),  # C6
        ("delay(delay(close, 3), 4)", "delay(close, 7)"),  # C6
        ("corr(close, volume, 10)", "corr(volume, close, 10)"),  # C7
        ("abs(abs(-ret))", "abs(ret)"),  # C8
        ("rank(rank(close))", "rank(close)"),  # C8
        ("rank(2 * close + 1)", "rank(close)"),  # C9
        ("ts_mean(close, 1)", "close"),  # C10
        ("2 * (-ts_std(ret, 20)) + 1", "-ts_std(ret, 20)"),  # C11
    ],
)
def test_canonical_hash_equivalence_rules_c1_to_c11(a: str, b: str) -> None:
    assert canonical_hash(a) == canonical_hash(b)


def test_canonical_hash_preserves_sign_and_zero_mul() -> None:
    assert canonical_hash("close") != canonical_hash("-close")
    # C5: 不做 x*0 -> 0（保持 NaN 传播语义）
    assert "close" in canonical_form("close * 0").sexpr


_MINI_DATA = _mini_data(40, 8)
_FIELD_ST = st.sampled_from(["open", "high", "low", "close", "volume", "turnover", "vwap", "ret"])


@st.composite
def _dsl_expr(draw: st.DrawFn, max_depth: int = 2) -> str:  # noqa: PLR0911
    if max_depth == 0:
        return draw(_FIELD_ST)
    choice = draw(st.integers(0, 6))
    if choice == 0:
        return draw(_FIELD_ST)
    if choice == 1:
        a = draw(_dsl_expr(max_depth - 1))
        b = draw(_dsl_expr(max_depth - 1))
        op = draw(st.sampled_from(["+", "-", "*"]))
        return f"({a} {op} {b})"
    if choice == 2:
        a = draw(_dsl_expr(max_depth - 1))
        c = draw(st.sampled_from([0.5, 1.0, 2.0, -3.0]))
        op = draw(st.sampled_from(["+", "-", "*", "/"]))
        return f"({a} {op} {c})"
    if choice == 3:
        return f"(-({draw(_dsl_expr(max_depth - 1))}))"
    if choice == 4:
        fn = draw(st.sampled_from(["abs", "sign", "rank"]))
        return f"{fn}({draw(_dsl_expr(max_depth - 1))})"
    if choice == 5:
        fn = draw(st.sampled_from(["delay", "delta", "ts_mean", "ts_max", "ts_min"]))
        w = draw(st.sampled_from([1, 2, 5]))
        return f"{fn}({draw(_dsl_expr(max_depth - 1))}, {w})"
    a = draw(_dsl_expr(max_depth - 1))
    b = draw(_dsl_expr(max_depth - 1))
    return f"corr({a}, {b}, 5)"


@settings(max_examples=30, deadline=None)
@given(expr=_dsl_expr())
def test_canonicalize_without_top_affine_is_numerically_equivalent(expr: str) -> None:
    canon_node = canonicalize(parse(expr), strip_top_affine=False)
    canon_expr = to_expr(canon_node)
    v_orig = evaluate(expr, _MINI_DATA)
    v_canon = evaluate(canon_expr, _MINI_DATA)
    assert np.allclose(v_orig.to_numpy(dtype=float), v_canon.to_numpy(dtype=float), atol=1e-10, equal_nan=True)

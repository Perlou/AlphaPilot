"""因子注册表、截面预处理与 DSL 编译桥接测试（迁移自 mini_quant/tests/test_factor_registry.py）。"""

from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from alphapilot.core.errors import PipelineError
from alphapilot.data.sources import synthetic_panel
from alphapilot.quant.dsl import DslFactorRow, canonical_hash, compile_to_factor, register_dsl_factors
from alphapilot.quant.factors import (
    FactorContext,
    FactorRegistry,
    default_registry,
    preprocess_cross_section,
)


def _fake_panel(n_days: int = 30, codes: tuple[str, ...] = ("A", "B", "C")) -> Any:
    dates = pd.bdate_range("2024-01-01", periods=n_days)
    px = pd.DataFrame(
        np.arange(n_days * len(codes), dtype=float).reshape(n_days, len(codes)) + 1.0,
        index=dates,
        columns=list(codes),
    )
    return SimpleNamespace(dates=dates, codes=pd.Index(codes), close=px)


def test_decorator_registers_and_returns_function() -> None:
    reg = FactorRegistry()

    @reg.register("my_factor", category="测试", description="示例")
    def my_factor(ctx: FactorContext) -> pd.DataFrame:
        return ctx.panel.close

    assert "my_factor" in reg
    assert reg.names() == ["my_factor"]
    assert reg.get("my_factor").fn is my_factor
    assert reg.table().iloc[0]["category"] == "测试"


def test_duplicate_name_raises_unless_overwrite() -> None:
    reg = FactorRegistry()
    reg.register("f")(lambda ctx: ctx.panel.close)
    with pytest.raises(ValueError, match="已注册"):
        reg.register("f")(lambda ctx: ctx.panel.close)

    def new_fn(ctx: FactorContext) -> pd.DataFrame:
        return ctx.panel.close

    reg.register("f", overwrite=True)(new_fn)
    assert reg.get("f").fn is new_fn


@pytest.mark.parametrize("bad", ["", "a-b", "has space", "中文"])
def test_invalid_names_rejected(bad: str) -> None:
    with pytest.raises(ValueError, match="因子名"):
        FactorRegistry().register(bad)


def test_unknown_factor_lists_registered() -> None:
    reg = FactorRegistry()
    reg.register("x")(lambda ctx: ctx.panel.close)
    with pytest.raises(KeyError, match="x"):
        reg.get("y")


def test_compute_reindexes_and_cleans_inf() -> None:
    reg = FactorRegistry()
    panel = _fake_panel()
    dates = panel.dates[[5, 10, 20]]

    @reg.register("ratio")
    def ratio(ctx: FactorContext) -> pd.DataFrame:
        out = ctx.at(ctx.panel.close)
        out.iloc[0, 0] = np.inf
        return out[["A", "B"]]

    df = reg.compute("ratio", FactorContext(panel, dates))
    assert list(df.columns) == ["A", "B", "C"]
    assert df.index.equals(dates)
    assert pd.isna(df.iloc[0, 0])
    assert df["C"].isna().all()


def test_compute_requires_dataframe() -> None:
    reg = FactorRegistry()
    reg.register("bad")(lambda _ctx: [1, 2, 3])  # type: ignore[arg-type, return-value]
    panel = _fake_panel()
    with pytest.raises(TypeError):
        reg.compute("bad", FactorContext(panel, panel.dates[:2]))


def test_context_at_uses_only_past_data() -> None:
    panel = _fake_panel()
    dates = panel.dates[[3, 10]]
    ctx = FactorContext(panel, dates)
    lag0 = ctx.at(panel.close, 0)
    lag5 = ctx.at(panel.close, 5)
    assert lag0.loc[dates[1], "A"] == panel.close.iloc[10]["A"]
    assert lag5.loc[dates[1], "A"] == panel.close.iloc[5]["A"]
    assert lag5.loc[dates[0]].isna().all()


def test_context_rejects_non_trading_dates() -> None:
    panel = _fake_panel()
    with pytest.raises(ValueError, match="调仓日"):
        FactorContext(panel, pd.DatetimeIndex(["2030-01-01"]))


def test_builtin_factors_registered_via_factory() -> None:
    reg = default_registry()
    for name in ("ep", "bp", "roe", "mom_12_1", "rev_1m", "lowvol", "lowturn", "size", "mom_20", "vol_20"):
        assert name in reg
    assert reg.get("ep").source == "Phase 7 build_factors"
    assert reg.get("ep").kind == "builtin"


def test_preprocess_cross_section_steps() -> None:
    rng = np.random.default_rng(0)
    codes = [f"S{i:02d}" for i in range(60)]
    x = pd.Series(rng.normal(size=60), index=codes)
    x.iloc[0] = 50.0
    sector = pd.Series(np.repeat(["a", "b", "c"], 20), index=codes)
    log_mcap = pd.Series(rng.normal(22.0, 1.0, 60), index=codes)
    x = x + log_mcap * 0.5 + sector.map({"a": 1.0, "b": 0.0, "c": -1.0})
    steps = preprocess_cross_section(x, sector, log_mcap)
    assert steps["winsorized"].max() < steps["raw"].max()
    z = steps["zscore"]
    assert abs(float(z.mean())) < 1e-9
    assert abs(float(z.std()) - 1.0) < 1e-9
    n = steps["neutralized"]
    assert float(n.groupby(sector).mean().abs().max()) < 0.2
    assert abs(float(np.corrcoef(n, log_mcap.reindex(n.index))[0, 1])) < 1e-6


def test_compile_and_register_dsl_factor_with_lookback_guard() -> None:
    panel = synthetic_panel(n=24, seed=7)
    expr = "-ts_std(ret, 20)"
    spec = compile_to_factor(expr, name="lowvol_20", family="低波")
    assert spec.kind == "dsl"
    assert spec.lookback == 20
    assert spec.canonical_hash == canonical_hash(expr)

    reg = default_registry()
    register_dsl_factors(reg, [DslFactorRow(name="lowvol_20", expr=expr, canonical_hash=canonical_hash(expr))])
    assert "lowvol_20" in reg

    # 预热期不足时拒绝运行
    too_early = FactorContext(panel, panel.dates[[5, 10]])
    with pytest.raises(PipelineError, match="预热数据不足"):
        reg.compute("lowvol_20", too_early)

    # 预热充足时正常输出宽表
    ok_ctx = FactorContext(panel, panel.dates[[30, 50]])
    out = reg.compute("lowvol_20", ok_ctx)
    assert out.shape == (2, 24)

    # 禁止覆盖内置因子名（roe 符合 DSL 3+ 字符命名规范但已作为内置因子注册）
    with pytest.raises(ValueError, match="已注册"):
        register_dsl_factors(reg, [DslFactorRow(name="roe", expr=expr, canonical_hash=canonical_hash(expr))])

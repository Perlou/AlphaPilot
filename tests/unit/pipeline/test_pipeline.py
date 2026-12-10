"""每日流水线、PaperExecutor、run_daily、InMemoryPipelineStore 与健康告警测试（迁移自 test_pipeline.py）。"""

from datetime import date
from typing import Any

import numpy as np
import pandas as pd
import pytest

from alphapilot.core.errors import PipelineError, SyntheticDataForbidden
from alphapilot.data.sources import synthetic_panel
from alphapilot.pipeline import (
    BuiltinFactorRow,
    DailyPipeline,
    InMemoryPipelineStore,
    StrategyVersionSpec,
    build_alerts,
    factor_health,
    feature_drift,
    nav_metrics,
    run_daily,
)
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.contracts import (
    DataSource,
    FactorEngine,
    Model,
    OrderPlanner,
    PortfolioConstructor,
    check,
)
from alphapilot.quant.portfolio import LotOrderPlanner, TopNPortfolio
from alphapilot.quant.rules.costs import CostModel
from alphapilot.trading.gateways.paper import PaperState
from alphapilot.trading.risk import RiskState

CODES = [f"6000{i:02d}" for i in range(40)]
DATES = pd.bdate_range("2024-11-01", "2024-12-31")
AS_OF = DATES[-1]


class FakeData:
    def __init__(self, last: pd.Timestamp = AS_OF, nan_ratio: float = 0.0) -> None:
        self.last = last
        rng = np.random.default_rng(1)
        self.px = pd.DataFrame(rng.uniform(5.0, 50.0, (len(DATES), len(CODES))), index=DATES, columns=CODES)
        if nan_ratio:
            self.px.iloc[-1, : int(len(CODES) * nan_ratio)] = np.nan

    def update(self, end: str) -> pd.Timestamp:  # noqa: ARG002
        return pd.Timestamp(self.last)

    def load_prices(self, start: str, end: str) -> pd.DataFrame:
        return self.px.loc[pd.Timestamp(start) : pd.Timestamp(end)]


class FakeFactors:
    def __init__(self, missing: float = 0.0) -> None:
        rng = np.random.default_rng(2)
        self.x = pd.DataFrame(rng.normal(size=(len(CODES), 3)), index=CODES, columns=["f1", "f2", "f3"])
        if missing:
            self.x.iloc[: int(len(CODES) * missing), 0] = np.nan

    def compute(self, date: Any) -> pd.DataFrame:  # noqa: ARG002
        return self.x


class MeanModel:
    def __init__(self, constant: bool = False) -> None:
        self.constant = constant
        self.fitted = False

    def fit(self, x: pd.DataFrame, y: pd.Series) -> "MeanModel":  # noqa: ARG002
        self.fitted = True
        return self

    def predict(self, x: pd.DataFrame) -> pd.Series:
        return pd.Series(1.0, index=x.index) if self.constant else x.mean(axis=1)


class BadPortfolio:
    def target_weights(self, scores: pd.Series, current: pd.Series) -> pd.Series:  # noqa: ARG002
        return pd.Series(0.03, index=scores.nlargest(20).index)


def make_pipeline(
    data: Any = None,
    factors: Any = None,
    model: Any = None,
    portfolio: Any = None,
    **kw: Any,
) -> DailyPipeline:
    return DailyPipeline(
        data or FakeData(),
        factors or FakeFactors(),
        model or MeanModel(),
        portfolio or TopNPortfolio(n_top=20, max_weight=0.1, max_turnover=0.3),
        LotOrderPlanner(CostModel(), min_order_value=1_000),
        n_top=20,
        max_weight=0.1,
        max_turnover=0.3,
        **kw,
    )


def test_fakes_satisfy_protocols() -> None:
    assert isinstance(FakeData(), DataSource)
    assert isinstance(FakeFactors(), FactorEngine)
    assert isinstance(MeanModel(), Model)
    assert isinstance(TopNPortfolio(), PortfolioConstructor)
    assert isinstance(LotOrderPlanner(), OrderPlanner)


def test_check_raises_pipeline_error() -> None:
    check(True, "ok")
    with pytest.raises(PipelineError, match="boom"):
        check(False, "boom")


def test_happy_path_from_cash() -> None:
    res = make_pipeline().run(AS_OF, pd.Series(dtype="int64"), cash=1_000_000)
    assert [s.status for s in res.steps] == ["OK"] * 5
    assert abs(float(res.target.sum()) - 1.0) < 1e-9
    assert len(res.target) == 20
    assert all(o.side == "BUY" for o in res.orders)
    assert len(res.orders) == 20
    assert all(o.volume % 100 == 0 for o in res.orders)
    assert sum(o.est_value + o.est_fee for o in res.orders) <= 1_000_000


def test_training_hook_is_called() -> None:
    model = MeanModel()
    idx = pd.MultiIndex.from_product([DATES[:2], CODES], names=["date", "code"])
    x_tr = pd.DataFrame(0.0, index=idx, columns=["f1", "f2", "f3"])
    y_tr = pd.Series(0.0, index=idx)
    res = make_pipeline(model=model, training_data=lambda _as_of: (x_tr, y_tr)).run(AS_OF, cash=1_000_000)
    assert model.fitted
    assert "训练样本" in res.steps[2].detail


def test_turnover_cap_respected_when_rebalancing() -> None:
    first = make_pipeline().run(AS_OF, cash=1_000_000)
    held = pd.Series({o.symbol: o.volume for o in first.orders})
    cash = 1_000_000 - sum(o.est_value + o.est_fee for o in first.orders)
    flipped = FakeFactors()
    flipped.x = -flipped.x
    res = make_pipeline(factors=flipped).run(AS_OF, held, cash=cash)
    assert res.info["turnover"] <= 0.3 + 1e-6
    assert res.orders[0].side == "SELL"


def test_stale_data_stops_pipeline() -> None:
    pipe = make_pipeline(data=FakeData(last=DATES[-2]))
    with pytest.raises(PipelineError, match="数据只更新到") as exc_info:
        pipe.run(AS_OF, cash=1_000_000)
    assert [s.status for s in exc_info.value.steps] == ["FAIL", "SKIP", "SKIP", "SKIP", "SKIP"]


def test_low_price_coverage_fails() -> None:
    with pytest.raises(PipelineError, match="覆盖率"):
        make_pipeline(data=FakeData(nan_ratio=0.5)).run(AS_OF, cash=1_000_000)


def test_factor_missing_rate_fails() -> None:
    with pytest.raises(PipelineError, match="缺失率过高"):
        make_pipeline(factors=FakeFactors(missing=0.4)).run(AS_OF, cash=1_000_000)


def test_degenerate_scores_fail() -> None:
    with pytest.raises(PipelineError, match="无区分度"):
        make_pipeline(model=MeanModel(constant=True)).run(AS_OF, cash=1_000_000)


def test_bad_weights_fail_before_orders() -> None:
    pipe = make_pipeline(portfolio=BadPortfolio())
    with pytest.raises(PipelineError, match="之和"):
        pipe.run(AS_OF, cash=1_000_000)
    assert [s.status for s in pipe.steps][-2:] == ["FAIL", "SKIP"]


def test_zero_equity_fails() -> None:
    with pytest.raises(PipelineError, match="权益"):
        make_pipeline().run(AS_OF, cash=0.0)


def test_run_daily_replay_and_forward_synthetic_guard() -> None:
    panel = synthetic_panel(n=60, seed=7)
    cfg = StrategyConfig(
        factors=("ep", "bp", "rev_1m", "lowvol"),
        model="equal",
        n_top=10,
        max_weight=0.15,
        max_turnover=0.5,
    )
    sv = StrategyVersionSpec(
        id="sv_01TEST",
        seq=1,
        factor_set=tuple(BuiltinFactorRow(n) for n in cfg.factors),
        config=cfg,
        config_hash="abc123",
        effective_from=date(2024, 1, 1),
    )
    state = PaperState(account_id="PAPER-1", trade_date=date(2024, 6, 28), cash=1_000_000.0)

    # forward 模式拒绝合成面板
    with pytest.raises(SyntheticDataForbidden):
        run_daily(sv, mode="forward", trade_date=date(2024, 6, 28), panel=panel, state=state)

    # replay 模式完整运行 7 步并落入 InMemoryPipelineStore（pl_<ULID>）
    store = InMemoryPipelineStore()
    outcome = run_daily(sv, mode="replay", trade_date=date(2024, 6, 28), panel=panel, state=state, store=store)
    assert outcome.run_id.startswith("pl_")
    assert outcome.status == "succeeded"
    assert outcome.execution_report is not None
    assert outcome.execution_report.reconciled is True
    assert len(outcome.steps) == 7
    assert outcome.next_state.cash < 1_000_000.0

    # Kill-Switch 状态下直接跳过
    halted_state = PaperState(
        account_id="PAPER-1",
        trade_date=date(2024, 7, 31),
        cash=outcome.next_state.cash,
        positions=outcome.next_state.positions,
        risk=RiskState(halted=True, halt_reason="manual halt"),
    )
    skipped = run_daily(sv, mode="replay", trade_date=date(2024, 7, 31), panel=panel, state=halted_state, store=store)
    assert skipped.status == "skipped_kill_switch"


def test_health_metrics_and_deterministic_alerts() -> None:
    dates = pd.bdate_range("2024-01-02", periods=30)
    nav = pd.Series(np.linspace(1.0, 0.80, 30), index=dates)
    bench = pd.Series(np.linspace(1.0, 1.05, 30), index=dates)
    nm = nav_metrics(nav, bench)
    assert nm["current_drawdown"] < -0.15

    ic_df = pd.DataFrame({"f1": [0.05] * 20 + [-0.02] * 6})
    fh = factor_health(ic_df, recent=6)
    assert fh.loc["f1", "status"] == "decay"

    rng = np.random.default_rng(0)
    x_tr = pd.DataFrame({"f1": rng.normal(0.0, 1.0, 200)})
    x_now = pd.DataFrame({"f1": rng.normal(2.5, 1.0, 200)})
    fd = feature_drift(x_tr, x_now)
    assert fd.loc["f1", "status"] == "drift"

    alerts = build_alerts(
        nav_m=nm,
        factor_h=fh,
        drift=fd,
        exec_summary={"fill_rate": 0.8, "arrival_bp": 45.0, "reconciled": False},
        pipeline_ok=False,
    )
    keys = {a.key for a in alerts}
    expected_keys = {
        "pipeline.failed",
        "nav.drawdown",
        "factor.f1",
        "drift.f1",
        "exec.fill_rate",
        "exec.slippage",
        "exec.reconcile",
    }
    assert expected_keys <= keys
    p1_keys = {a.key for a in alerts if a.level == "P1"}
    assert {"pipeline.failed", "exec.reconcile"} == p1_keys

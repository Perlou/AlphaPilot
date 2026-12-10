"""测试 quant.models、quant.backtest 与 quant.research（含 K8/R11/R14/IS-only SealedWindowError）。"""

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from alphapilot.core.errors import SealedWindowError
from alphapilot.data.panel import PanelDataSource
from alphapilot.data.sources import synthetic_panel
from alphapilot.quant.backtest import (
    capacity_at,
    factor_quantile_backtest,
    factor_topn_backtest,
    vectorized_backtest,
)
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.models import (
    LABEL_LAG,
    SklearnModel,
    make_model,
    make_regressor,
    training_dates,
)
from alphapilot.quant.research import (
    JsonlTrialLog,
    ResearchContext,
    SampleSplit,
    Window,
    make_split,
    qtc09_split,
    run_grid,
    run_study,
    yearly_table,
)


def test_hgb_disables_early_stopping_and_gbdt_fallback() -> None:
    hgb = make_model("hgb", seed=42)
    assert isinstance(hgb, SklearnModel)
    assert hgb.estimator.early_stopping is False

    reg = make_regressor(seed=42, n_estimators=20)
    assert reg is not None


def test_training_dates_enforces_label_lag() -> None:
    dates = pd.bdate_range("2020-01-31", periods=10, freq="BME")
    tr = training_dates(dates, dates[5], window=3, label_lag=LABEL_LAG)
    # d_5 时最新可用标签是 d_3，窗口 3 → d_1, d_2, d_3
    assert list(tr) == list(dates[1:4])
    assert len(training_dates(dates, dates[1], window=3, label_lag=LABEL_LAG)) == 0


def test_vectorized_backtest_close_and_next_open() -> None:
    dates = pd.bdate_range("2024-01-02", periods=6)
    close = pd.Series([10.0, 10.5, 11.0, 10.8, 11.2, 11.5], index=dates)
    open_ = pd.Series([10.0, 10.2, 10.6, 10.9, 10.9, 11.3], index=dates)
    sig = pd.Series([1.0, 1.0, 1.0, 0.0, 0.0, 1.0], index=dates)
    bt_c = vectorized_backtest(close, sig, cost_rate=0.001, execution="close")
    bt_o = vectorized_backtest(close, sig, cost_rate=0.001, open_=open_, execution="next_open")
    assert len(bt_c) == 6
    assert len(bt_o) == 6
    assert float(bt_c["nav"].iloc[-1]) > 1.0
    assert float(bt_o["nav"].iloc[-1]) > 0.9


def test_sample_split_windows_and_qtc09_dates() -> None:
    split = qtc09_split(data_end=date(2025, 2, 28))
    assert split.holdout_window_id == "ho:2023-01-01:2025-02-14"
    assert split.window_of(date(2022, 12, 31)) is Window.IS
    assert split.window_of(date(2023, 1, 1)) is Window.HOLDOUT
    assert split.window_of(date(2025, 2, 14)) is Window.HOLDOUT
    assert split.window_of(date(2025, 2, 15)) is Window.RESERVED
    assert split.window_of(date(2025, 2, 28)) is Window.RESERVED
    assert split.window_of(date(2025, 3, 1)) is Window.FORWARD

    assert split.touches_sealed(date(2020, 1, 1), date(2022, 12, 31)) is False
    assert split.touches_sealed(date(2022, 1, 1), date(2023, 6, 1)) is True
    assert split.classify_range(date(2022, 1, 1), date(2025, 2, 20)) is Window.RESERVED
    assert split.classify_range(date(2022, 1, 1), date(2024, 12, 31)) is Window.HOLDOUT
    assert split.classify_range(date(2025, 3, 1), date(2025, 4, 1)) is Window.FORWARD

    # 往返序列化与 auto 构造
    restored = SampleSplit.from_dict(split.to_dict())
    assert restored == split
    cal = pd.bdate_range("2019-01-02", "2025-02-28")
    auto_split = make_split(
        {
            "split_id": "auto_v2",
            "is_start": "2019-07-01",
            "is_end": "2022-12-31",
            "embargo_days": 5,
            "holdout_start": "2023-01-01",
            "holdout_end": "auto",
            "data_end": "auto",
        },
        calendar=cal,
    )
    assert auto_split.data_end == cal[-1].date()
    assert auto_split.holdout_end < auto_split.data_end


def test_research_context_run_grid_and_is_only_guard(tmp_path: Path) -> None:
    panel = synthetic_panel(n=60, seed=7)
    ds = PanelDataSource(panel)
    ctx = ResearchContext(ds)
    split = qtc09_split(data_end=panel.dates[-1].date())

    base = StrategyConfig(
        factors=("ep", "bp", "rev_1m", "lowvol"),
        model="equal",
        n_top=10,
        max_weight=0.15,
        max_turnover=0.5,
        is_start="2020-01-01",
        is_end="2022-12-31",
        oos_start="2023-01-01",
        oos_end="2024-12-31",
    )

    # IS 越界进入封存窗口必须抛 SealedWindowError
    bad_cfg = base.with_(is_end="2023-06-30")
    with pytest.raises(SealedWindowError):
        run_grid(ctx, [bad_cfg], split=split)

    log = JsonlTrialLog(tmp_path / "trials.jsonl")
    table, is_excess, runs = run_grid(ctx, [base, base.with_(model="ridge")], split=split, log=log)
    assert len(table) == 2
    assert len(log) == 2
    assert len(is_excess) == 2
    # run_grid 只回测 IS 区间
    first_run = next(iter(runs.values()))
    assert first_run.frame.index.max() <= pd.Timestamp(split.is_end)
    yt = yearly_table(first_run)
    assert "excess" in yt.columns

    # 单因子回测接口
    raw_f = ctx.engine(base).panel(ctx.dates)["rev_1m"]
    f_bt = factor_topn_backtest(raw_f, ctx.period_ret, ctx.sellable, n_top=10)
    assert len(f_bt.nav()) > 0
    f_q = factor_quantile_backtest(raw_f, ctx.period_ret, n_quantiles=5, min_obs=10)
    assert "long_short" in f_q.columns

    # 精简 run_study（用 2 个成本倍数与 IS-only）
    study = run_study(ctx, base, split=split, cost_multipliers=(0.0, 1.0), aums=np.logspace(6, 9, 5))
    assert study.best in study.runs
    assert (study.cost_table["window"] == "IS").all()
    assert capacity_at(study.capacity, 0.05) > 0.0

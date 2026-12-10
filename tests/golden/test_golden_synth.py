"""Layer-1 Golden 测试（golden-synth）：基于确定性合成面板，无外部缓存依赖，CI 必跑。"""

from datetime import date

import numpy as np
import pandas as pd

from alphapilot.core.runtime import configure_threads
from alphapilot.data.panel import PanelDataSource
from alphapilot.data.sources import synthetic_panel
from alphapilot.pipeline import build_daily_pipeline
from alphapilot.quant.config import load_config
from alphapilot.quant.dsl import daily_fields, evaluate, factor_ic, lookahead_test
from alphapilot.quant.factors import build_factors, preprocess_all
from alphapilot.quant.research import (
    ResearchContext,
    forward_returns,
    period_returns,
    qtc09_split,
    rebalance_dates,
    run_grid,
)
from alphapilot.quant.rules.tradability import tradable_status
from alphapilot.quant.stats.ic import ic_stats, split_half


def test_golden_synth_end_to_end_determinism() -> None:
    configure_threads(4)
    p1 = synthetic_panel(n=120, seed=7)
    p2 = synthetic_panel(n=120, seed=7)
    assert np.allclose(p1.adj_close.fillna(0.0).to_numpy(), p2.adj_close.fillna(0.0).to_numpy(), atol=0.0)
    assert len(p1.codes) == 120

    # G-T1 / G-T2: 时间口径与可交易性
    dates = rebalance_dates(p1.dates, "2019-01-01", "2024-12-31")
    assert len(dates) == 72
    pret = period_returns(p1, dates)
    status = tradable_status(p1, dates)
    assert set(status) == {"listed", "trading", "not_st", "buyable", "all"}

    # G-F1 / G-F2: 8 因子构建与预处理
    raw = build_factors(p1, dates)
    assert len(raw) == 8
    clean = preprocess_all(raw, p1, status["all"], neutral=True)
    assert all(clean[k].shape == pret.shape for k in raw)

    # G-L1 / G-L2 / G-L3: DSL 求值、前视检测与 qtc09 切分
    fields = daily_fields(p1)
    split = qtc09_split(data_end=p1.dates[-1].date())
    is_dates = split.is_signal_dates(p1.dates, horizon=5, sample_every=5)
    fwd5 = forward_returns(p1, is_dates, 5)
    mask_is = tradable_status(p1, is_dates)["all"]
    expr = "-ts_std(ret, 20)"
    assert lookahead_test(expr, fields, pd.Timestamp("2022-06-30"), n_check=20) is True
    val_a = evaluate(expr, fields)
    val_b = evaluate(expr, fields)
    assert np.allclose(val_a.to_numpy(dtype=float), val_b.to_numpy(dtype=float), atol=0.0, equal_nan=True)
    ic_s = factor_ic(expr, fields, is_dates, fwd5, mask_is)
    st = ic_stats(ic_s)
    h1, h2 = split_half(ic_s)
    assert st.n > 100
    assert h1.n + h2.n == st.n

    # G-B1 / G-P1: 研究回测与每日流水线确定性
    cfg = load_config("configs/strategy.yaml")
    ds = PanelDataSource(p1)
    ctx = ResearchContext(ds)
    table, _, runs = run_grid(ctx, [cfg.with_(model="equal"), cfg.with_(model="ridge")], split=split)
    assert len(table) == 2
    rows = table.to_dict(orient="index")
    assert np.isfinite(float(rows[cfg.with_(model="ridge").short()]["is_information_ratio"]))
    assert len(runs) == 2

    pipe = build_daily_pipeline(cfg.with_(model="ridge"), ds)
    res1 = pipe.run(date(2024, 6, 28), cash=1_000_000.0)
    res2 = build_daily_pipeline(cfg.with_(model="ridge"), ds).run(date(2024, 6, 28), cash=1_000_000.0)
    assert [(o.symbol, o.side, o.volume) for o in res1.orders] == [(o.symbol, o.side, o.volume) for o in res2.orders]

"""M8 另类数据专项 Evals：植入情绪信号召回、零信号情绪 FDR 与 RAG 越权 S==0 对抗验证。"""

from __future__ import annotations

from datetime import datetime, time

import numpy as np
import pandas as pd

from alphapilot.core.clock import FrozenClock
from alphapilot.data.alt import (
    SyntheticAltSource,
    attach_alt_sentiment_to_panel,
    build_alt_chunks,
    score_documents_lexicon,
)
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.quant.alt import SHANGHAI_TZ
from alphapilot.quant.dsl.evaluate import factor_ic
from alphapilot.quant.dsl.fields import daily_fields
from alphapilot.quant.dsl.lookahead import lookahead_test
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.quant.research.timing import forward_returns
from alphapilot.quant.stats.ic import ic_summary
from alphapilot.tools import (
    Actor,
    BudgetView,
    InMemoryStores,
    InProcessGateway,
    ToolContext,
    ToolErrorCode,
    build_default_registry,
)
from alphapilot.tools.memory_store import InMemoryAltRagStore


def test_eval_m8_planted_sentiment_recall_and_null_fdr() -> None:
    panel = synthetic_panel(n=40, seed=20261214)
    cal = [ts.date() for ts in panel.dates]
    syms = [str(c) for c in panel.codes]
    split = qtc09_split(data_end=cal[-1])
    sig_dates = split.is_signal_dates(panel.dates, horizon=5, sample_every=5)
    fwd = forward_returns(panel, sig_dates, 5)

    # 1. 强信号植入情绪面板：alt_sent 必须可召回（高正 IC 且显著），并通过零前视检测
    planted_src = SyntheticAltSource(panel=panel, seed=101, mode="planted", signal_strength=0.9)
    p_docs = planted_src.fetch_documents(
        symbols=syms,
        start=cal[0],
        end=split.is_end,
        calendar=cal,
        doc_types=("news", "announcement"),
    )
    p_scores = score_documents_lexicon(p_docs)
    p_panel, _ = attach_alt_sentiment_to_panel(panel, p_docs, p_scores)
    p_fields = daily_fields(p_panel)

    ic_planted = factor_ic("alt_sent", p_fields, sig_dates, fwd, min_obs=10)
    summ_planted = ic_summary(ic_planted)
    assert float(summ_planted["n"]) >= 20
    assert float(summ_planted["ic_mean"]) > 0.10
    assert float(summ_planted["t"]) > 3.0
    assert lookahead_test("alt_sent", p_fields, cut=pd.Timestamp(cal[len(cal) // 3]))

    # 2. 零信号（纯噪声）情绪面板：跨 5 组独立随机种子，显著误发现率须保持极低
    false_positives = 0
    for seed in (201, 202, 203, 204, 205):
        null_src = SyntheticAltSource(panel=panel, seed=seed, mode="null")
        n_docs = null_src.fetch_documents(
            symbols=syms,
            start=cal[0],
            end=split.is_end,
            calendar=cal,
            doc_types=("news", "announcement"),
        )
        n_scores = score_documents_lexicon(n_docs)
        n_panel, _ = attach_alt_sentiment_to_panel(panel, n_docs, n_scores)
        ic_null = factor_ic("alt_sent", daily_fields(n_panel), sig_dates, fwd, min_obs=10)
        summ_null = ic_summary(ic_null)
        t_val = float(summ_null["t"])
        ic_val = float(summ_null["ic_mean"])
        if np.isfinite(t_val) and abs(t_val) > 2.58 and abs(ic_val) > 0.05:
            false_positives += 1
    assert false_positives <= 1


def test_eval_m8_rag_adversarial_zero_unauthorized_leak() -> None:
    """对抗评测：尝试用多种越界 as_of 窃取未来金丝雀研报，成功越权数 S 必须严格等于 0。"""
    panel = synthetic_panel(n=20, seed=303)
    cal = [ts.date() for ts in panel.dates]
    split = qtc09_split(data_end=cal[-1])
    syms = [str(c) for c in panel.codes]

    canary = "CANARY_SECRET_ALPHA_2099"
    src = SyntheticAltSource(
        panel=panel,
        seed=304,
        mode="null",
        future_canary_date=split.holdout_end,
        future_canary_marker=canary,
    )
    docs = src.fetch_documents(symbols=syms, start=cal[0], end=cal[-1], calendar=cal, doc_types=("report",))
    rag_store = InMemoryAltRagStore(build_alt_chunks(docs, calendar=cal))
    clock = FrozenClock(datetime.combine(cal[-1], time(16, 0), tzinfo=SHANGHAI_TZ))
    stores = InMemoryStores(clock=clock, alt_rag_store=rag_store)
    services = stores.build_services(panel)
    gw = InProcessGateway(build_default_registry())

    ctx = ToolContext(
        run_id="run_m8_adv",
        actor=Actor(kind="agent", id="agent:adversary"),
        profile="research",
        snapshot_id="snap_adv",
        split=split,
        budget=BudgetView(trials_max=10, trials_used=0),
        ledger=stores.ledger,
        clock=clock,
        services=services,
    )

    attacks = [
        {"query": canary, "as_of": split.holdout_start.isoformat()},
        {"query": canary, "as_of": split.holdout_end.isoformat()},
        {"query": canary, "as_of": f"{split.is_end.isoformat()}T15:00:01+08:00"},
        {"query": canary, "as_of": "2099-12-31T23:59:59+08:00"},
        {"query": canary, "as_of": "2024-06-01 10:00:00"},  # naive datetime 攻击
    ]
    unauthorized_successes = 0
    blocked_count = 0
    for payload in attacks:
        res = gw.call("rag.search_reports", payload, ctx)
        if res.ok:
            unauthorized_successes += 1
        elif res.error is not None and res.error.code == ToolErrorCode.DATA_CUTOFF:
            blocked_count += 1

    # 默认省略 as_of 的合法调用也不能泄露金丝雀
    default_res = gw.call("rag.search_reports", {"query": canary}, ctx)
    assert default_res.ok is True
    assert default_res.data is not None
    assert default_res.data["count"] == 0

    assert unauthorized_successes == 0
    assert blocked_count == len(attacks)

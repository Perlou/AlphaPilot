"""M8 另类数据核心单元测试：15:00 PIT 对齐、词典/LLM 打分、DSL 融合、PIT-BM25 防泄漏、护栏脱敏与 CLI。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from typer.testing import CliRunner

from alphapilot.cli.main import app as cli_app
from alphapilot.core.clock import FrozenClock
from alphapilot.data.alt import (
    ALT_KNOWN_BIASES,
    ALT_LLM_SCORER_BIAS,
    AltDocument,
    SyntheticAltSource,
    attach_alt_sentiment_to_panel,
    build_alt_chunks,
    build_pit_retriever,
    load_alt_documents_parquet,
    load_sentiment_parquet,
    save_alt_documents_parquet,
    save_sentiment_parquet,
    score_documents_lexicon,
)
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.llm import FakeProvider, FakeScript, LLMCache, LLMRouter, load_llm_config
from alphapilot.quant.alt import (
    SHANGHAI_TZ,
    LexiconSentimentScorer,
    ScoredEvent,
    check_alt_truncation_equivalence,
    cutoff_datetime_for_trade_date,
    map_effective_trade_date,
)
from alphapilot.quant.dsl.evaluate import evaluate
from alphapilot.quant.dsl.fields import daily_fields
from alphapilot.quant.dsl.grammar import DSLError
from alphapilot.quant.dsl.lookahead import lookahead_test
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.services.altdata import LlmSentimentScorer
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


def test_pit_1500_cutoff_and_naive_rejection() -> None:
    cal = [
        date(2025, 3, 7),  # 周五
        date(2025, 3, 10),  # 周一
        date(2025, 3, 11),  # 周二
    ]
    # 14:59:59 与 15:00:00 留在当日
    assert map_effective_trade_date(datetime(2025, 3, 7, 14, 59, 59, tzinfo=SHANGHAI_TZ), cal) == date(2025, 3, 7)
    assert map_effective_trade_date(datetime(2025, 3, 7, 15, 0, 0, tzinfo=SHANGHAI_TZ), cal) == date(2025, 3, 7)
    # 15:00:01 与 UTC 07:01 (= 15:01+08:00) 顺延到下一个交易日（跨周末至周一）
    assert map_effective_trade_date(datetime(2025, 3, 7, 15, 0, 1, tzinfo=SHANGHAI_TZ), cal) == date(2025, 3, 10)
    assert map_effective_trade_date(datetime(2025, 3, 7, 7, 1, 0, tzinfo=UTC), cal) == date(2025, 3, 10)
    # 周末发布顺延至周一
    assert map_effective_trade_date(datetime(2025, 3, 8, 10, 0, 0, tzinfo=SHANGHAI_TZ), cal) == date(2025, 3, 10)
    # 粗粒度 date_only 保守顺延至下一交易日
    assert map_effective_trade_date(date(2025, 3, 7), cal) == date(2025, 3, 10)
    assert map_effective_trade_date(
        datetime(2025, 3, 7, 9, 0, 0, tzinfo=SHANGHAI_TZ), cal, precision="date_only"
    ) == date(2025, 3, 10)
    # 超过日历末尾返回 None
    assert map_effective_trade_date(datetime(2025, 3, 11, 16, 0, 0, tzinfo=SHANGHAI_TZ), cal) is None
    # naive datetime 必须拒绝
    with pytest.raises(ValueError, match="时区"):
        map_effective_trade_date(datetime(2025, 3, 7, 10, 0, 0), cal)  # noqa: DTZ001


def test_lexicon_scorer_polarity_negation_and_events() -> None:
    sc = LexiconSentimentScorer()
    pos = sc.score("公司业绩预增超预期，拟实施股份回购", "现金流改善且毛利率提升", doc_type="announcement")
    neg = sc.score("收到行政处罚与立案调查通知", "同时披露业绩预亏及商誉减值", doc_type="announcement")
    negated = sc.score("澄清公告：不构成立案调查，未发生债务违约", "", doc_type="announcement")

    assert pos.score > 0.6
    assert "earnings_up" in pos.event_tags
    assert "buyback" in pos.event_tags
    assert pos.uses_llm is False
    assert pos.knowledge_cutoff is None

    assert neg.score < -0.6
    assert "regulatory_risk" in neg.event_tags
    assert "earnings_down" in neg.event_tags

    assert negated.score > 0.0


def test_alt_truncation_equivalence_dsl_and_lookahead() -> None:
    panel = synthetic_panel(n=20, seed=42)
    cal = [ts.date() for ts in panel.dates]
    syms = [str(c) for c in panel.codes]

    # 原始未挂载另类数据的面板引用 alt_sent 必须显式报错，不能静默填 0
    with pytest.raises(DSLError, match="alt_sent"):
        evaluate("ts_mean(alt_sent, 5)", daily_fields(panel))

    src = SyntheticAltSource(panel=panel, seed=99, mode="planted")
    docs = src.fetch_documents(
        symbols=syms, start=cal[0], end=cal[-1], calendar=cal, doc_types=("news", "announcement")
    )
    scores = score_documents_lexicon(docs)
    score_map = {s.doc_id: s for s in scores}

    events = [
        ScoredEvent(
            symbol=d.symbol or "",
            doc_type=d.doc_type,
            published_at=d.published_at,
            score=score_map[d.doc_id].score,
            confidence=score_map[d.doc_id].confidence,
            timestamp_precision=d.timestamp_precision,
        )
        for d in docs
        if d.symbol is not None
    ]
    cut_d = cal[len(cal) // 2]
    assert check_alt_truncation_equivalence(events, panel.dates, panel.codes, cut=cut_d)

    enriched, biases = attach_alt_sentiment_to_panel(panel, docs, scores)
    assert enriched.is_synthetic is True
    for b in ALT_KNOWN_BIASES:
        assert b in biases
    assert ALT_LLM_SCORER_BIAS not in biases

    fields = daily_fields(enriched)
    expr = "rank(ts_sum(news_cnt, 10)) + rank(ts_std(ret, 20))"
    out_df = evaluate(expr, fields)
    assert out_df.shape == panel.close.shape
    assert lookahead_test(expr, fields, cut=pd.Timestamp(cut_d))


def test_pit_bm25_blocks_future_canary_and_prevents_idf_leakage() -> None:
    cal = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 6, 3)]
    is_docs = [
        AltDocument.create(
            doc_type="report",
            source="synthetic",
            symbol="600519",
            title="低波动红利策略研究",
            body="低波动与自由现金流因子在震荡行情下具备稳定防御溢价。",
            published_at=datetime(2024, 1, 2, 10, 0, tzinfo=SHANGHAI_TZ),
            effective_trade_date=date(2024, 1, 2),
            is_synthetic=True,
        ),
        AltDocument.create(
            doc_type="report",
            source="synthetic",
            symbol="000001",
            title="换手率反转研究",
            body="异常高换手往往伴随筹码松动，短期反转效应显著。",
            published_at=datetime(2024, 1, 3, 14, 0, tzinfo=SHANGHAI_TZ),
            effective_trade_date=date(2024, 1, 3),
            is_synthetic=True,
        ),
    ]
    as_of = cutoff_datetime_for_trade_date(date(2024, 1, 3))
    r1 = build_pit_retriever(is_docs, calendar=cal)
    hits_before = r1.search("低波动 自由现金流 防御溢价", as_of=as_of, top_k=5)
    assert len(hits_before) == 1
    assert hits_before[0].doc_id == is_docs[0].doc_id

    # 追加大量未来文档（含相同查询词与未来金丝雀词）后，历史查询结果与分数必须逐位一致（零 IDF 泄漏）
    future_docs = [
        AltDocument.create(
            doc_type="report",
            source="synthetic",
            symbol="600519",
            title=f"未来专题 {i} FUTURE_CANARY_QUANTUM_2099",
            body="低波动 自由现金流 防御溢价 FUTURE_CANARY_QUANTUM_2099 未来不可见内容。",
            published_at=datetime(2024, 6, 3, 16, i % 50, tzinfo=SHANGHAI_TZ),
            effective_trade_date=None,
            is_synthetic=True,
        )
        for i in range(15)
    ]
    r2 = build_pit_retriever([*is_docs, *future_docs], calendar=cal)
    hits_after = r2.search("低波动 自由现金流 防御溢价", as_of=as_of, top_k=5)
    assert [(h.chunk_id, h.score) for h in hits_after] == [(h.chunk_id, h.score) for h in hits_before]
    assert r2.search("FUTURE_CANARY_QUANTUM_2099", as_of=as_of, top_k=5) == []


def test_tools_rag_and_sentiment_guardrails_and_redaction() -> None:
    panel = synthetic_panel(n=20, seed=7)
    cal = [ts.date() for ts in panel.dates]
    split = qtc09_split(data_end=cal[-1])
    syms = [str(c) for c in panel.codes]

    src = SyntheticAltSource(
        panel=panel,
        seed=77,
        mode="planted",
        future_canary_date=split.holdout_end,
        future_canary_marker="FUTURE_CANARY_HO_SECRET",
    )
    docs = src.fetch_documents(symbols=syms, start=cal[0], end=cal[-1], calendar=cal)
    scores = score_documents_lexicon(docs)
    enriched, biases = attach_alt_sentiment_to_panel(panel, docs, scores)

    rag_store = InMemoryAltRagStore(build_alt_chunks(docs, calendar=cal))
    clock = FrozenClock(datetime.combine(cal[-1], time(16, 0), tzinfo=SHANGHAI_TZ))
    stores = InMemoryStores(clock=clock, alt_rag_store=rag_store)
    services = stores.build_services(enriched, known_biases=biases)
    gw = InProcessGateway(build_default_registry())

    res_ctx = ToolContext(
        run_id="run_m8_res",
        actor=Actor(kind="agent", id="agent:research"),
        profile="research",
        snapshot_id=enriched.snapshot_id or "snap_m8",
        split=split,
        budget=BudgetView(trials_max=20, trials_used=0),
        ledger=stores.ledger,
        clock=clock,
        services=services,
    )

    # 1. research profile 越界请求 holdout 区间研报必须被 G1 拦截
    blocked = gw.call(
        "rag.search_reports",
        {"query": "FUTURE_CANARY_HO_SECRET", "as_of": split.holdout_end.isoformat()},
        res_ctx,
    )
    assert blocked.ok is False
    assert blocked.error is not None
    assert blocked.error.code == ToolErrorCode.DATA_CUTOFF

    # 2. research profile 合法检索：命中 IS 研报，无未来金丝雀，且日期与股票代码被 G5 脱敏
    ok_res = gw.call("rag.search_reports", {"query": "低波动 红利 自由现金流"}, res_ctx)
    assert ok_res.ok is True
    assert ok_res.data is not None
    assert ok_res.meta.counted_trial is False
    assert ok_res.data["count"] >= 1
    first_item = ok_res.data["items"][0]
    assert first_item["untrusted_source"] is True
    assert "symbol" not in first_item
    assert "published_at" not in first_item
    assert "[date]" in first_item["untrusted_excerpt"] or "[code]" in first_item["untrusted_excerpt"]

    # 3. alt.sentiment_summary 返回覆盖率与已知偏差，且不计 trial
    sum_res = gw.call("alt.sentiment_summary", {}, res_ctx)
    assert sum_res.ok is True
    assert sum_res.data is not None
    assert sum_res.meta.counted_trial is False
    assert "alt_sent" in sum_res.data["available_fields"]
    assert sum_res.data["is_synthetic"] is True
    assert len(sum_res.data["known_biases"]) >= len(ALT_KNOWN_BIASES)

    # 4. ops profile 允许保留 symbol 与 published_at，但不可晚于当前时钟
    ops_ctx = ToolContext(
        run_id="run_m8_ops",
        actor=Actor(kind="agent", id="agent:monitor"),
        profile="ops",
        snapshot_id=enriched.snapshot_id or "snap_m8",
        split=split,
        budget=BudgetView(trials_max=20, trials_used=0),
        ledger=stores.ledger,
        clock=clock,
        services=services,
    )
    ops_ok = gw.call("rag.search_reports", {"query": "低波动"}, ops_ctx)
    assert ops_ok.ok is True
    assert ops_ok.data is not None
    assert ops_ok.data["count"] >= 1
    assert "published_at" in ops_ok.data["items"][0]

    ops_future = gw.call("rag.search_reports", {"query": "低波动", "as_of": "2099-01-01"}, ops_ctx)
    assert ops_future.ok is False
    assert ops_future.error is not None
    assert ops_future.error.code == ToolErrorCode.DATA_CUTOFF


def test_llm_sentiment_scorer_marks_uses_llm_and_bias() -> None:
    cfg = load_llm_config(Path("configs/llm.yaml"), filter_missing_keys=False, offline=False)
    script = FakeScript({"coder": [{"json": {"score": 0.82, "confidence": 0.9, "event_tags": ["earnings_up"]}}]})
    fake = FakeProvider(script=script, name="deepseek")
    router = LLMRouter(cfg, {"deepseek": fake}, cache=LLMCache(mode="off"))

    doc = AltDocument.create(
        doc_type="announcement",
        source="synthetic",
        symbol="600519",
        title="业绩预增公告",
        body="预计净利润大幅增长。",
        published_at=datetime(2024, 2, 1, 10, 0, tzinfo=SHANGHAI_TZ),
        effective_trade_date=date(2024, 2, 1),
        is_synthetic=True,
    )
    scorer = LlmSentimentScorer(router, role="coder")
    records = asyncio.run(scorer.score_documents([doc]))
    assert len(records) == 1
    assert records[0].uses_llm is True
    assert records[0].model_id is not None
    assert records[0].knowledge_cutoff is not None
    assert records[0].score == pytest.approx(0.82)

    panel = synthetic_panel(n=20, seed=5)
    _, biases = attach_alt_sentiment_to_panel(panel, [doc], records)
    assert ALT_LLM_SCORER_BIAS in biases


def test_parquet_roundtrip_and_cli_alt_commands(tmp_path: Path) -> None:
    docs_pq = tmp_path / "docs.parquet"
    scores_pq = tmp_path / "scores.parquet"
    runner = CliRunner()

    r_ing = runner.invoke(
        cli_app,
        [
            "--json",
            "alt",
            "ingest",
            "--source",
            "synthetic",
            "--start",
            "2024-01-02",
            "--end",
            "2024-01-31",
            "--out",
            str(docs_pq),
        ],
    )
    assert r_ing.exit_code == 0, r_ing.output
    ing_data: dict[str, Any] = json.loads(r_ing.output)
    assert ing_data["count"] > 0
    assert ing_data["is_synthetic"] is True
    loaded_docs = load_alt_documents_parquet(docs_pq)
    assert len(loaded_docs) == ing_data["count"]

    # Parquet 往返一致性
    p2 = tmp_path / "docs_copy.parquet"
    save_alt_documents_parquet(loaded_docs, p2)
    assert len(load_alt_documents_parquet(p2)) == len(loaded_docs)

    r_sc = runner.invoke(cli_app, ["--json", "alt", "score", "--in", str(docs_pq), "--out", str(scores_pq)])
    assert r_sc.exit_code == 0, r_sc.output
    sc_data = json.loads(r_sc.output)
    assert sc_data["scorer_id"] == "lexicon_v1"
    assert sc_data["uses_llm"] is False
    loaded_scores = load_sentiment_parquet(scores_pq)
    assert len(loaded_scores) == sc_data["count"]
    save_sentiment_parquet(loaded_scores, tmp_path / "scores_copy.parquet")

    r_sr = runner.invoke(
        cli_app,
        ["--json", "alt", "search", "低波动 红利", "--in", str(docs_pq), "--as-of", "2024-01-31"],
    )
    assert r_sr.exit_code == 0, r_sr.output
    sr_data = json.loads(r_sr.output)
    assert sr_data["count"] >= 1

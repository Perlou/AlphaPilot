"""M8 另类数据真实 Postgres 16 集成测试：Alembic 0002 迁移、只追加触发器、幂等入库、SQL PIT RAG 与审计链。"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from alphapilot.core.clock import FrozenClock
from alphapilot.data.alt import AltDocument, SentimentRecord, score_documents_lexicon
from alphapilot.db.audit import verify_audit_chain_sync
from alphapilot.db.engine import create_async_engine_ap, create_sync_engine, make_async_session_factory
from alphapilot.quant.alt import SHANGHAI_TZ, cutoff_datetime_for_trade_date
from alphapilot.services.altdata import PgAltDataService

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_m8_pg_altdata_ingest_immutability_pit_rag_and_audit(migrated_db: str) -> None:
    a_eng = create_async_engine_ap(migrated_db, pool_size=2)
    a_sf = make_async_session_factory(a_eng)
    s_eng = create_sync_engine(migrated_db, pool_size=2, max_overflow=0)
    try:
        clock = FrozenClock(datetime(2026, 12, 14, 8, 0, tzinfo=UTC))
        svc = PgAltDataService(a_sf, clock=clock)
        cal = [date(2024, 3, 8), date(2024, 3, 11), date(2024, 6, 3)]

        doc_is = AltDocument.create(
            doc_type="report",
            source="synthetic",
            symbol="600519",
            title="高自由现金流低波动深度报告",
            body="自由现金流稳定且历史波动率偏低的标的在长期回测中具备优异风险收益比。",
            published_at=datetime(2024, 3, 8, 14, 30, tzinfo=SHANGHAI_TZ),
            effective_trade_date=date(2024, 3, 8),
            is_synthetic=True,
        )
        doc_after_close = AltDocument.create(
            doc_type="announcement",
            source="synthetic",
            symbol="600519",
            title="盘后业绩预增与股份回购公告",
            body="公司预计本期净利润大幅增长，拟实施股份回购。",
            published_at=datetime(2024, 3, 8, 18, 0, tzinfo=SHANGHAI_TZ),
            effective_trade_date=date(2024, 3, 11),
            is_synthetic=True,
        )
        doc_future = AltDocument.create(
            doc_type="report",
            source="synthetic",
            symbol="600519",
            title="未来绝密研报 PG_CANARY_2099",
            body="包含未来金丝雀词 PG_CANARY_2099，绝对禁止在 2024-03-08 15:00 前被检索到。",
            published_at=datetime(2024, 6, 3, 10, 0, tzinfo=SHANGHAI_TZ),
            effective_trade_date=date(2024, 6, 3),
            is_synthetic=True,
        )

        # 1. 首次入库与二次幂等入库
        r1 = await svc.ingest_documents([doc_is, doc_after_close, doc_future], calendar=cal, actor="admin:m8")
        assert r1["documents_inserted"] == 3
        assert r1["chunks_inserted"] >= 3

        r2 = await svc.ingest_documents([doc_is, doc_after_close, doc_future], calendar=cal, actor="admin:m8")
        assert r2["documents_inserted"] == 0
        assert r2["chunks_inserted"] == 0

        # 2. 只追加触发器：禁止 UPDATE / DELETE 历史另类文档
        async with a_sf() as sess:
            with pytest.raises(DBAPIError):
                await sess.execute(
                    text("UPDATE ap.alt_documents SET title = 'tampered' WHERE doc_id = :id"),
                    {"id": doc_is.doc_id},
                )
            await sess.rollback()

        # 3. 情绪分入库（词典 + LLM 双打分器共存）与读取
        lex_scores = score_documents_lexicon([doc_is, doc_after_close])
        llm_score = SentimentRecord(
            doc_id=doc_after_close.doc_id,
            scorer_id="llm:deepseek-v4-pro:test",
            score=0.91,
            confidence=0.95,
            event_tags=("earnings_up", "buyback"),
            uses_llm=True,
            model_id="deepseek-v4-pro",
            knowledge_cutoff=date(2026, 3, 1),
            scored_at=clock.now_utc(),
        )
        saved = await svc.save_sentiment_scores([*lex_scores, llm_score], actor="admin:m8")
        assert saved == 3

        loaded_docs, loaded_lex = await svc.load_documents_and_scores(scorer_id="lexicon_v1")
        assert len(loaded_docs) == 3
        assert len(loaded_lex) == 2

        # 4. Postgres Point-in-Time 检索：as_of=2024-03-08 15:00 绝不能命中未来金丝雀或盘后公告
        as_of_mar8 = cutoff_datetime_for_trade_date(date(2024, 3, 8))
        hits_is = await svc.search_reports_pit("自由现金流 低波动", as_of=as_of_mar8, doc_types=("report",), top_k=5)
        assert len(hits_is) == 1
        assert hits_is[0].doc_id == doc_is.doc_id

        hits_canary_early = await svc.search_reports_pit(
            "PG_CANARY_2099", as_of=as_of_mar8, doc_types=("report",), top_k=5
        )
        assert hits_canary_early == []

        # 推进 as_of 至 2024-06-03 15:00 后可以命中未来研报
        as_of_jun3 = cutoff_datetime_for_trade_date(date(2024, 6, 3))
        hits_canary_late = await svc.search_reports_pit(
            "PG_CANARY_2099", as_of=as_of_jun3, doc_types=("report",), top_k=5
        )
        assert len(hits_canary_late) == 1
        assert hits_canary_late[0].doc_id == doc_future.doc_id

        # 5. 审计哈希链完整无损
        with Session(s_eng) as s:
            audit_res = verify_audit_chain_sync(s, python_cross_check=True)
            assert audit_res.ok is True
            assert audit_res.problems == []
    finally:
        await a_eng.dispose()
        s_eng.dispose()

"""Worker 任务处理器：`research.start` 与 `research.resume`（architecture.md §4.1、api.md §4.3）。"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

from langgraph.types import Command
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, sessionmaker

from alphapilot.agents.common.deps import NodeDeps, RunCancelled
from alphapilot.agents.research.graph import build_research_graph
from alphapilot.agents.research.state import (
    CriticThresholds,
    ResearchCfg,
    ResearchSplit,
    ResumePayload,
    TrialBudget,
    initial_research_state,
)
from alphapilot.core.clock import Clock, SystemClock
from alphapilot.core.settings import Settings
from alphapilot.data.alt.models import AltDocType, AltDocument, SentimentRecord
from alphapilot.data.alt.store import attach_alt_sentiment_to_panel
from alphapilot.data.lake import Lake
from alphapilot.data.panel import FactorPanel, load_course_panel
from alphapilot.data.snapshot import FileSnapshotRepository
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.db.jobs import JobRecord
from alphapilot.db.models import AltChunkRow, AltDocumentRow, AltSentimentScoreRow
from alphapilot.db.repos import PgStores
from alphapilot.llm import (
    Accounting,
    AnthropicProvider,
    DeepSeekProvider,
    FakeProvider,
    FakeScript,
    FileCacheBackend,
    LLMCache,
    LLMConfig,
    LLMRouter,
    OllamaProvider,
    Provider,
    load_llm_config,
)
from alphapilot.quant.alt.chunker import TextChunk
from alphapilot.quant.alt.pit import SHANGHAI_TZ, TimestampPrecision, normalize_published_at
from alphapilot.quant.alt.retriever import PitBm25Retriever
from alphapilot.quant.research.splits import SampleSplit
from alphapilot.services.altdata import serialize_rag_hits
from alphapilot.services.runs import RunsService
from alphapilot.tools import InProcessGateway, build_default_registry
from alphapilot.tools.context import AltRagStore, HoldoutDataView, IsDataView, ToolContext, ToolServices
from alphapilot.tools.guards import InMemorySessionLimiter

PanelLoader = Callable[[str], tuple[FactorPanel, list[str]]]
ProviderFactory = Callable[[LLMConfig, dict[str, Any]], dict[str, Provider]]


class PgCancelToken:
    """基于 Postgres research_runs.cancel_requested 的协作式取消令牌。"""

    def __init__(self, sync_sf: sessionmaker[Session]) -> None:
        self._sf = sync_sf

    def is_cancelled(self, run_id: str) -> bool:
        with self._sf() as session:
            row = session.execute(
                text("SELECT cancel_requested, status::text FROM ap.research_runs WHERE id = :id"),
                {"id": run_id},
            ).first()
            if row is None:
                return True
            return bool(row[0]) or str(row[1]) == "cancelled"

    def raise_if_cancelled(self, run_id: str) -> None:
        if self.is_cancelled(run_id):
            raise RunCancelled(f"研究 run {run_id} 已被取消")


class PgAltRagStore:
    """基于同步 SQLAlchemy 会话的 Point-in-Time 研报/公告检索引擎（满足 AltRagStore 协议）。"""

    def __init__(self, sync_sf: sessionmaker[Session]) -> None:
        self._sf = sync_sf

    def search(
        self,
        query: str,
        *,
        as_of: datetime,
        as_of_trade_date: date | None = None,
        symbol: str | None = None,
        doc_types: Any = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        as_of_cn = normalize_published_at(as_of, precision="exact")
        stmt = select(AltChunkRow).where(AltChunkRow.published_at <= as_of_cn.astimezone(UTC))
        if as_of_trade_date is not None:
            stmt = stmt.where(
                AltChunkRow.effective_trade_date.is_not(None),
                AltChunkRow.effective_trade_date <= as_of_trade_date,
            )
        if symbol is not None:
            stmt = stmt.where(AltChunkRow.symbol == symbol)
        if doc_types is not None:
            stmt = stmt.where(AltChunkRow.doc_type.in_(list(doc_types)))

        with self._sf() as session:
            rows = session.execute(stmt).scalars().all()

        chunks = [
            TextChunk(
                chunk_id=r.chunk_id,
                doc_id=r.doc_id,
                chunk_index=r.chunk_index,
                content=r.content,
                published_at=r.published_at.astimezone(SHANGHAI_TZ),
                effective_trade_date=r.effective_trade_date,
                symbol=r.symbol,
                doc_type=r.doc_type,
                is_synthetic=r.is_synthetic,
                title=r.title,
            )
            for r in rows
        ]
        retriever = PitBm25Retriever(chunks)
        hits = retriever.search(
            query,
            as_of=as_of_cn,
            as_of_trade_date=as_of_trade_date,
            symbol=symbol,
            doc_types=doc_types,
            top_k=top_k,
        )
        return serialize_rag_hits(hits)


def _has_pg_alt_chunks(sync_sf: sessionmaker[Session]) -> bool:
    try:
        with sync_sf() as session:
            row = session.execute(text("SELECT 1 FROM ap.alt_chunks LIMIT 1")).first()
            return row is not None
    except SQLAlchemyError:
        return False


def _maybe_attach_pg_alt_sentiment(
    sync_sf: sessionmaker[Session],
    panel: FactorPanel,
    biases: list[str],
    *,
    scorer_id: str = "lexicon_v1",
) -> tuple[FactorPanel, list[str]]:
    """当 Postgres 中存在另类文档与情绪打分时，自动按 15:00 PIT 规则挂载至 FactorPanel。"""
    try:
        with sync_sf() as session:
            doc_rows = (
                session.execute(select(AltDocumentRow).where(AltDocumentRow.doc_type.in_(["news", "announcement"])))
                .scalars()
                .all()
            )
            if not doc_rows:
                return panel, biases
            sc_rows = (
                session.execute(select(AltSentimentScoreRow).where(AltSentimentScoreRow.scorer_id == scorer_id))
                .scalars()
                .all()
            )
            if not sc_rows:
                return panel, biases
    except SQLAlchemyError:
        return panel, biases

    docs = [
        AltDocument(
            doc_id=r.doc_id,
            doc_type=cast(AltDocType, r.doc_type),
            source=r.source,
            symbol=r.symbol,
            title=r.title,
            body=r.body,
            published_at=r.published_at.astimezone(SHANGHAI_TZ),
            timestamp_precision=cast(TimestampPrecision, r.timestamp_precision),
            effective_trade_date=r.effective_trade_date,
            is_synthetic=r.is_synthetic,
            metadata=dict(r.metadata_ or {}),
        )
        for r in doc_rows
    ]
    scores = [
        SentimentRecord(
            doc_id=r.doc_id,
            scorer_id=r.scorer_id,
            score=float(r.score),
            confidence=float(r.confidence),
            event_tags=tuple(str(t) for t in (r.event_tags or [])),
            uses_llm=bool(r.uses_llm),
            model_id=r.model_id,
            knowledge_cutoff=r.knowledge_cutoff,
            scored_at=r.scored_at,
        )
        for r in sc_rows
    ]
    attached, alt_biases = attach_alt_sentiment_to_panel(panel, docs, scores)
    merged_biases = list(biases)
    for b in alt_biases:
        if b not in merged_biases:
            merged_biases.append(b)
    return attached, merged_biases


def default_panel_loader(settings: Settings, sync_sf: sessionmaker[Session]) -> PanelLoader:
    """根据 snapshot_id 从数据湖或合成面板加载 FactorPanel（并自动挂载已入库的 M8 另类情绪宽表）。"""

    def _load(snapshot_id: str) -> tuple[FactorPanel, list[str]]:
        with sync_sf() as session:
            row = session.execute(
                text("SELECT is_synthetic, known_biases, date_min, date_max FROM ap.data_snapshots WHERE id = :id"),
                {"id": snapshot_id},
            ).first()
        biases: list[str] = []
        is_syn = False
        if row is not None:
            is_syn = bool(row[0])
            raw_b = row[1]
            if isinstance(raw_b, list):
                for b in raw_b:
                    if isinstance(b, dict) and b.get("code"):
                        biases.append(str(b["code"]))
                    elif isinstance(b, str):
                        biases.append(b)
        if not is_syn and (settings.lake_dir / "snapshots" / f"{snapshot_id}.json").exists():
            lake = Lake(settings.lake_dir)
            repo = FileSnapshotRepository(settings.lake_dir)
            snap = repo.load(snapshot_id)
            panel = load_course_panel(lake, snap)
            return _maybe_attach_pg_alt_sentiment(sync_sf, panel, biases)

        # 合成快照或无本地 lake 文件时，确定性重建合成面板（绑定 snapshot_id）
        syn = synthetic_panel(n=32, seed=7)
        syn.snapshot_id = snapshot_id
        if "synthetic_data" not in biases:
            biases.append("synthetic_data")
        return _maybe_attach_pg_alt_sentiment(sync_sf, syn, biases)

    return _load


def _build_default_providers(llm_cfg: LLMConfig, _run_cfg: dict[str, Any]) -> dict[str, Provider]:
    providers: dict[str, Provider] = {}
    if "deepseek" in llm_cfg.providers and os.environ.get("DEEPSEEK_API_KEY"):
        providers["deepseek"] = DeepSeekProvider(llm_cfg.providers["deepseek"])
    if "anthropic" in llm_cfg.providers and os.environ.get("ANTHROPIC_API_KEY"):
        providers["anthropic"] = AnthropicProvider(llm_cfg.providers["anthropic"])
    if "ollama" in llm_cfg.providers:
        providers["ollama"] = OllamaProvider(llm_cfg.providers["ollama"])
    providers["fake"] = FakeProvider(FakeScript({"meta": {"name": "empty_fake"}}))
    return providers


def _build_pg_tool_services(
    stores: PgStores,
    panel: FactorPanel,
    *,
    universe_id: str,
    known_biases: list[str],
    sync_sf: sessionmaker[Session],
    alt_rag_store: AltRagStore | None = None,
) -> ToolServices:
    is_cache: dict[tuple[str, str, int, int, date | None], IsDataView] = {}
    ho_cache: dict[tuple[str, str, int, int], HoldoutDataView] = {}
    lock = threading.Lock()
    limiter = InMemorySessionLimiter()

    def _data_view_factory(ctx: ToolContext, requested_end: date | None = None) -> IsDataView:
        key = (ctx.snapshot_id, ctx.split.split_id, ctx.horizon, ctx.sample_every, requested_end)
        with lock:
            cached = is_cache.get(key)
            if cached is not None:
                return cached
            view = IsDataView(
                panel,
                snapshot_id=ctx.snapshot_id,
                split=ctx.split,
                horizon=ctx.horizon,
                sample_every=ctx.sample_every,
                universe_id=universe_id,
                known_biases=known_biases,
                requested_end=requested_end,
                strict_cutoff=ctx.strict_cutoff,
            )
            is_cache[key] = view
            return view

    def _holdout_view_factory(ctx: ToolContext) -> HoldoutDataView:
        key = (ctx.snapshot_id, ctx.split.split_id, ctx.horizon, ctx.sample_every)
        with lock:
            cached = ho_cache.get(key)
            if cached is not None:
                return cached
            view = HoldoutDataView(
                panel,
                snapshot_id=ctx.snapshot_id,
                split=ctx.split,
                horizon=ctx.horizon,
                sample_every=ctx.sample_every,
            )
            ho_cache[key] = view
            return view

    def _run_kind(run_id: str) -> Any:
        with sync_sf() as session:
            row = session.execute(
                text("SELECT kind::text FROM ap.research_runs WHERE id = :id"),
                {"id": run_id},
            ).first()
            return str(row[0]) if row is not None else "research"

    return ToolServices(
        data_view_factory=_data_view_factory,
        holdout_view_factory=_holdout_view_factory,
        factor_repo=stores.factors,
        approval_reader=stores.approvals,
        backtest_repo=stores.backtests,
        events=stores.events,
        audit=stores.audit,
        ops_store=stores.ops_store,
        session_limiter=limiter,
        run_kind_lookup=_run_kind,
        alt_rag_store=alt_rag_store,
    )


class ResearchJobHandler:
    """驱动 LangGraph Research Graph 执行 `research.start` 与 `research.resume` 任务。"""

    def __init__(
        self,
        *,
        settings: Settings,
        async_sf: async_sessionmaker[AsyncSession],
        sync_sf: sessionmaker[Session],
        checkpointer: Any,
        panel_loader: PanelLoader | None = None,
        provider_factory: ProviderFactory | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._settings = settings
        self._async_sf = async_sf
        self._sync_sf = sync_sf
        self._checkpointer = checkpointer
        self._panel_loader = panel_loader or default_panel_loader(settings, sync_sf)
        self._provider_factory = provider_factory or _build_default_providers
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._runs_svc = RunsService()

    def _build_deps_and_cfg(self, run_row: Any) -> tuple[NodeDeps, ResearchCfg, PgStores]:
        raw_cfg = dict(run_row.cfg) if isinstance(run_row.cfg, dict) else {}
        sp = raw_cfg.get("splits", {})
        split_obj = SampleSplit(
            split_id=str(sp.get("split_id") or run_row.split_id),
            is_start=date.fromisoformat(str(sp["is_start"])),
            is_end=date.fromisoformat(str(sp["is_end"])),
            embargo_days=int(sp.get("embargo_days", 0)),
            holdout_start=date.fromisoformat(str(sp["holdout_start"])),
            holdout_end=date.fromisoformat(str(sp["holdout_end"])),
            data_end=date.fromisoformat(str(sp.get("data_end") or sp["holdout_end"])),
        )
        panel, biases = self._panel_loader(str(run_row.snapshot_id))

        res_yaml = self._settings.research.get("research", {}) if isinstance(self._settings.research, dict) else {}
        critic_yaml = self._settings.research.get("critic", {}) if isinstance(self._settings.research, dict) else {}
        overrides = dict(raw_cfg.get("llm_overrides") or {})
        use_fake = any(str(v).startswith("fake:") for v in overrides.values())
        llm_cfg = load_llm_config(
            self._settings.config_dir / "llm.yaml",
            offline=self._settings.offline or use_fake,
            filter_missing_keys=not use_fake,
        )
        providers = self._provider_factory(llm_cfg, raw_cfg)

        stores = PgStores(self._sync_sf, clock=self._clock)
        alt_rag: AltRagStore | None = PgAltRagStore(self._sync_sf) if _has_pg_alt_chunks(self._sync_sf) else None
        tool_services = _build_pg_tool_services(
            stores,
            panel,
            universe_id="course_panel_v1",
            known_biases=biases,
            sync_sf=self._sync_sf,
            alt_rag_store=alt_rag,
        )
        cache_mode: Any = "off" if use_fake else llm_cfg.cache.mode
        cache = LLMCache(mode=cache_mode, backend=FileCacheBackend(Path(llm_cfg.cache.file_dir)))
        accounting = Accounting(
            budget=llm_cfg.budget,
            store=stores.llm_accounting,
            events=stores.events,
            clock=self._clock,
        )
        router = LLMRouter(
            llm_cfg, providers, cache=cache, accounting=accounting, events=stores.events, clock=self._clock
        )
        gw = InProcessGateway(build_default_registry())

        research_cfg = ResearchCfg(
            snapshot_id=str(run_row.snapshot_id),
            splits=ResearchSplit(
                split_id=split_obj.split_id,
                is_start=split_obj.is_start.isoformat(),
                is_end=split_obj.is_end.isoformat(),
                embargo_days=split_obj.embargo_days,
                holdout_start=split_obj.holdout_start.isoformat(),
                holdout_end=split_obj.holdout_end.isoformat(),
                holdout_window_id=split_obj.holdout_window_id,
                data_end=split_obj.data_end.isoformat(),
            ),
            horizon=int(raw_cfg.get("horizon", res_yaml.get("horizon", 5))),
            sample_every=int(raw_cfg.get("sample_every", res_yaml.get("sample_every", 5))),
            k_hypotheses=int(raw_cfg.get("k_hypotheses", res_yaml.get("k_hypotheses", 3))),
            budget=TrialBudget(
                max_trials=int(run_row.max_trials),
                max_llm_usd=float(run_row.max_llm_usd),
                report_reserve_usd=llm_cfg.budget.report_reserve_usd,
            ),
            holdout_limit=int(raw_cfg.get("holdout_limit", res_yaml.get("holdout_limit", 2))),
            target_candidates=int(raw_cfg.get("target_candidates", res_yaml.get("target_candidates", 2))),
            max_variants_per_hypothesis=int(res_yaml.get("max_variants_per_hypothesis", 2)),
            max_plan_rounds=int(res_yaml.get("max_plan_rounds", 2)),
            max_repairs=int(res_yaml.get("max_repairs", 2)),
            holdout_corr_threshold=float(res_yaml.get("holdout_corr_threshold", 0.95)),
            approval_ttl_hours=int(raw_cfg.get("approval_ttl_hours", res_yaml.get("approval_ttl_hours", 168))),
            critic=CriticThresholds.model_validate(critic_yaml) if critic_yaml else CriticThresholds(),
            llm_overrides=overrides,
        )

        deps = NodeDeps(
            gateway=gw,
            router=router,
            stores=stores,
            services=tool_services,
            split_obj=split_obj,
            snapshot_id=str(run_row.snapshot_id),
            llm_cfg=llm_cfg,
            clock=self._clock,
            cancel_token=PgCancelToken(self._sync_sf),
            known_biases=biases,
            is_synthetic=panel.is_synthetic,
            n_symbols=len(panel.codes),
            date_start=panel.dates[0].date().isoformat(),
            date_end=panel.dates[-1].date().isoformat(),
            alt_fields_available=tuple(sorted(panel.alt_fields.keys())),
        )
        return deps, research_cfg, stores

    async def handle(self, job: JobRecord) -> dict[str, Any]:
        run_id = str(job.payload.get("run_id") or "")
        if not run_id:
            raise ValueError(f"job {job.id} 缺少 run_id")

        async with self._async_sf() as session:
            run_row = (
                await session.execute(text("SELECT * FROM ap.research_runs WHERE id = :id"), {"id": run_id})
            ).first()
            if run_row is None:
                return {"status": "missing_run", "run_id": run_id}
            if str(run_row.status) in ("completed", "cancelled"):
                return {"status": f"already_{run_row.status}", "run_id": run_id}
            if bool(run_row.cancel_requested):
                await self._runs_svc.finalize_cancelled_run(session, run_id=run_id)
                await session.commit()
                return {"status": "cancelled", "run_id": run_id}

            await session.execute(
                text(
                    """
                    UPDATE ap.research_runs
                       SET status = 'running',
                           started_at = coalesce(started_at, now()),
                           version = version + 1,
                           updated_at = now()
                     WHERE id = :id
                    """
                ),
                {"id": run_id},
            )
            await session.commit()

        deps, research_cfg, stores = self._build_deps_and_cfg(run_row)
        graph = build_research_graph(deps, checkpointer=self._checkpointer)
        config: dict[str, Any] = {"configurable": {"thread_id": run_id}}

        try:
            if job.kind == "research.start":
                init_state = initial_research_state(run_id=run_id, goal=str(run_row.goal), cfg=research_cfg)
                await graph.ainvoke(init_state, config=config, durability="sync")
            elif job.kind == "research.resume":
                snap = await graph.aget_state(config)
                if not snap.interrupts:
                    return {"status": "no_pending_interrupt", "run_id": run_id}
                intr = snap.interrupts[0]
                rp = ResumePayload(
                    run_id=run_id,
                    approval_id=str(job.payload["approval_id"]),
                    gate="holdout" if str(job.payload.get("gate")) == "holdout" else "register",
                    decision=job.payload["decision"],
                    selected=list(job.payload.get("selected") or []),
                    names=dict(job.payload["names"]) if job.payload.get("names") else None,
                    decided_by=str(job.payload.get("decided_by") or "system"),
                    reason=str(job.payload.get("reason") or ""),
                )
                await graph.ainvoke(Command(resume={intr.id: rp.model_dump()}), config=config, durability="sync")
            else:
                raise ValueError(f"不支持的任务类型：{job.kind}")
        except RunCancelled:
            async with self._async_sf() as session:
                await self._runs_svc.finalize_cancelled_run(session, run_id=run_id)
                await session.commit()
            return {"status": "cancelled", "run_id": run_id}

        return await self._reconcile_post_step(graph=graph, config=config, run_id=run_id, stores=stores)

    async def _reconcile_post_step(
        self,
        *,
        graph: Any,
        config: dict[str, Any],
        run_id: str,
        stores: PgStores,
    ) -> dict[str, Any]:
        snap = await graph.aget_state(config)
        if snap.interrupts:
            intr = snap.interrupts[0]
            intr_val = dict(intr.value) if isinstance(intr.value, dict) else {}
            apv_id = str(intr_val.get("approval_id") or "")
            gate = str(intr_val.get("gate") or "holdout")
            if apv_id and getattr(intr, "id", None):
                stores.approvals.set_interrupt_id(apv_id, str(intr.id))
            stores.events.emit(
                run_id=run_id,
                node=f"gate_{gate}",
                event_type="interrupt",
                payload={"kind": "enter", "gate": gate, "approval_id": apv_id},
            )
            async with self._async_sf() as session:
                await session.execute(
                    text(
                        """
                        UPDATE ap.research_runs
                           SET status = 'awaiting_approval', version = version + 1, updated_at = now()
                         WHERE id = :id AND status = 'running'
                        """
                    ),
                    {"id": run_id},
                )
                await session.commit()
            return {"status": "awaiting_approval", "run_id": run_id, "approval_id": apv_id, "gate": gate}

        # 到达 END：持久化研究报告并将 run 置为 completed
        vals: dict[str, Any] = dict(snap.values or {})
        outcome_raw = vals.get("outcome")
        outcome_str = (
            str(getattr(outcome_raw, "value", outcome_raw)) if outcome_raw is not None else "negative_exhausted"
        )
        report_tpl = str(vals.get("report_template") or "")
        report_md = str(vals.get("report_md") or "")
        faith_ok = bool(vals.get("faithfulness_passed", True))
        faith_issues = list(vals.get("faithfulness_issues") or [])
        rewrites = int(vals.get("report_rewrites", 0))

        async with self._async_sf() as session:
            if report_md or report_tpl:
                await session.execute(
                    text(
                        """
                        INSERT INTO ap.research_reports (
                          run_id, markdown_template, markdown_rendered, facts,
                          faithfulness_passed, faithfulness_issues, rewrites
                        ) VALUES (
                          :rid, :tpl, :md, CAST(:facts AS jsonb),
                          :fp, CAST(:fi AS jsonb), :rw
                        )
                        ON CONFLICT (run_id) DO UPDATE SET
                          markdown_template = EXCLUDED.markdown_template,
                          markdown_rendered = EXCLUDED.markdown_rendered,
                          faithfulness_passed = EXCLUDED.faithfulness_passed,
                          faithfulness_issues = EXCLUDED.faithfulness_issues,
                          rewrites = EXCLUDED.rewrites,
                          updated_at = now()
                        """
                    ),
                    {
                        "rid": run_id,
                        "tpl": report_tpl or report_md,
                        "md": report_md or report_tpl,
                        "facts": json.dumps({"outcome": outcome_str, "run_id": run_id}),
                        "fp": faith_ok,
                        "fi": json.dumps(faith_issues, ensure_ascii=False, default=str),
                        "rw": rewrites,
                    },
                )
            await session.execute(
                text(
                    """
                    UPDATE ap.research_runs
                       SET status = 'completed',
                           outcome = CAST(:outcome AS ap.run_outcome),
                           finished_at = coalesce(finished_at, now()),
                           manifest = CAST(:manifest AS jsonb),
                           version = version + 1,
                           updated_at = now()
                     WHERE id = :id AND status NOT IN ('cancelled')
                    """
                ),
                {
                    "outcome": outcome_str,
                    "manifest": json.dumps(
                        {
                            "run_id": run_id,
                            "outcome": outcome_str,
                            "faithfulness_passed": faith_ok,
                            "approvals": vals.get("approvals", {}),
                        },
                        ensure_ascii=False,
                        default=str,
                    ),
                    "id": run_id,
                },
            )
            await session.commit()
        return {"status": "completed", "run_id": run_id, "outcome": outcome_str}

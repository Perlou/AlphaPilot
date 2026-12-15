"""生产闭环 Worker 任务处理器：data.update、pipeline.daily、monitor.daily（ROADMAP M6、spec §6.2）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, cast

import structlog
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alphapilot.core.clock import CN_TZ
from alphapilot.core.settings import Settings
from alphapilot.data.alt.models import AltDocType, AltDocument, SentimentRecord
from alphapilot.data.alt.store import attach_alt_sentiment_to_panel
from alphapilot.data.lake import Lake
from alphapilot.data.panel import FactorPanel, load_course_panel
from alphapilot.data.refresh import refresh_lake
from alphapilot.data.snapshot import FileSnapshotRepository
from alphapilot.db.jobs import JobRecord, enqueue_job_async
from alphapilot.db.models import AltDocumentRow, AltSentimentScoreRow
from alphapilot.llm import (
    Accounting,
    FileCacheBackend,
    InMemoryAccountingStore,
    LLMCache,
    LLMConfig,
    LLMRouter,
    Provider,
    load_llm_config,
)
from alphapilot.quant.alt.pit import SHANGHAI_TZ, TimestampPrecision
from alphapilot.services.auth import Principal
from alphapilot.services.monitor import MonitorDailyService
from alphapilot.services.paper import PaperTradingService
from alphapilot.worker.handlers import _build_default_providers

_LOG = structlog.get_logger(__name__)

PanelLoaderFn = Callable[[str | None], tuple[FactorPanel, str]]
RouterFactoryFn = Callable[[], LLMRouter | None]


class ProductionJobHandlers:
    """处理生产闭环异步队列任务：data.update → pipeline.daily → monitor.daily。"""

    def __init__(
        self,
        *,
        settings: Settings,
        async_sf: async_sessionmaker[AsyncSession],
        panel_loader: PanelLoaderFn | None = None,
        router_factory: RouterFactoryFn | None = None,
    ) -> None:
        self._settings = settings
        self._async_sf = async_sf
        self._panel_loader = panel_loader
        self._router_factory = router_factory
        self._paper = PaperTradingService()
        self._monitor = MonitorDailyService()

    def _default_router(self) -> LLMRouter | None:
        if self._router_factory is not None:
            return self._router_factory()
        cfg_path = self._settings.config_dir / "llm.yaml"
        if not cfg_path.exists():
            return None
        llm_cfg: LLMConfig = load_llm_config(cfg_path)
        providers: dict[str, Provider] = _build_default_providers(llm_cfg, {})
        if not providers:
            return None
        return LLMRouter(
            llm_cfg,
            providers=providers,
            accounting=Accounting(budget=llm_cfg.budget, store=InMemoryAccountingStore()),
            cache=LLMCache(mode=llm_cfg.cache.mode, backend=FileCacheBackend(Path(llm_cfg.cache.file_dir))),
        )

    def _load_panel_for_date(self, snapshot_id: str | None) -> tuple[FactorPanel, str]:
        if self._panel_loader is not None:
            return self._panel_loader(snapshot_id)
        lake = Lake(self._settings.lake_dir)
        repo = FileSnapshotRepository(lake.snapshots_dir)
        manifests = repo.list_manifests()
        if not manifests:
            raise RuntimeError("数据湖中尚无快照，请先执行 `ap data import-qtc` 或 `ap data update`")
        man = repo.load(snapshot_id) if snapshot_id else manifests[-1]
        panel = load_course_panel(lake, manifest=man)
        return panel, str(man.snapshot_id or snapshot_id or "snap_latest")

    async def handle_data_update(self, job: JobRecord) -> dict[str, Any]:
        """刷新数据湖并同步写入 ap.data_snapshots；若 chain=True 则串联投递 pipeline.daily。"""
        payload = job.payload
        td_str = str(payload.get("date") or datetime.now(CN_TZ).date().isoformat())
        td = date.fromisoformat(td_str)
        universe_id = str(payload.get("universe_id") or "hs300_current")
        chain = bool(payload.get("chain", False))
        account_id = str(payload.get("account_id") or "paper-main")

        lake = Lake(self._settings.lake_dir)
        rep = await asyncio.to_thread(
            refresh_lake,
            lake,
            universe_id=universe_id,
            end_date=td,
            create_snap=True,
        )

        # 若产出了快照，幂等登记到 ap.data_snapshots
        if rep.snapshot_id and rep.snapshot_manifest is not None:
            man = rep.snapshot_manifest
            async with self._async_sf() as session:
                await session.execute(
                    text(
                        """
                        INSERT INTO ap.data_snapshots (
                          id, universe_id, as_of, date_min, date_max, n_symbols,
                          is_synthetic, content_hash, manifest_path, known_biases, quality_summary
                        ) VALUES (
                          :id, :uid, :as_of, :dmin, :dmax, :nsym,
                          :syn, :chash, :mpath, CAST(:biases AS jsonb), CAST(:qsum AS jsonb)
                        )
                        ON CONFLICT (content_hash) DO NOTHING
                        """
                    ),
                    {
                        "id": rep.snapshot_id,
                        "uid": man.universe_id,
                        "as_of": man.as_of,
                        "dmin": man.date_min,
                        "dmax": man.date_max,
                        "nsym": man.n_symbols,
                        "syn": man.is_synthetic,
                        "chash": man.content_hash,
                        "mpath": str(lake.snapshots_dir / f"{rep.snapshot_id}.json"),
                        "biases": json.dumps([b.to_dict() for b in man.known_biases], ensure_ascii=False),
                        "qsum": json.dumps({"issues": rep.quality_issue_count}, ensure_ascii=False),
                    },
                )
                if chain:
                    # M9：除主账户外，自动为全部活跃 forward 影子/A/B 模拟盘账户并行投递独立幂等流水线任务
                    fwd_rows = (
                        await session.execute(
                            text(
                                """
                                SELECT id FROM ap.paper_accounts
                                 WHERE mode = 'forward' AND status = 'active'
                                 ORDER BY id ASC
                                """
                            )
                        )
                    ).all()
                    target_accounts: list[str] = [account_id]
                    target_accounts.extend(str(r.id) for r in fwd_rows if str(r.id) != account_id)
                    for target_acc in target_accounts:
                        await enqueue_job_async(
                            session,
                            kind="pipeline.daily",
                            payload={
                                "date": td_str,
                                "account_id": target_acc,
                                "mode": "forward",
                                "snapshot_id": rep.snapshot_id,
                                "chain": target_acc == account_id,
                            },
                            unique_key=f"pipeline.daily:{target_acc}:{td_str}",
                        )
                await session.commit()

        _LOG.info("worker.data_update.done", date=td_str, snapshot_id=rep.snapshot_id, updated=rep.symbols_updated)
        return rep.to_dict()

    async def _maybe_attach_alt_sentiment(
        self,
        session: AsyncSession,
        panel: FactorPanel,
        *,
        scorer_id: str = "lexicon_v1",
    ) -> FactorPanel:
        """为每日生产流水线挂载确定性 15:00 PIT 另类情绪宽表（仅消费非 LLM 预计算分，严守 R7）。"""
        if panel.alt_fields:
            return panel
        try:
            doc_rows = (
                (
                    await session.execute(
                        select(AltDocumentRow).where(AltDocumentRow.doc_type.in_(["news", "announcement"]))
                    )
                )
                .scalars()
                .all()
            )
            if not doc_rows:
                return panel
            sc_rows = (
                (
                    await session.execute(
                        select(AltSentimentScoreRow).where(
                            AltSentimentScoreRow.scorer_id == scorer_id,
                            AltSentimentScoreRow.uses_llm.is_(False),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if not sc_rows:
                return panel
        except SQLAlchemyError:
            return panel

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
                uses_llm=False,
                model_id=r.model_id,
                knowledge_cutoff=r.knowledge_cutoff,
                scored_at=r.scored_at,
            )
            for r in sc_rows
        ]
        attached, _biases = attach_alt_sentiment_to_panel(panel, docs, scores)
        return attached

    async def handle_pipeline_daily(self, job: JobRecord) -> dict[str, Any]:
        """执行每日模拟盘流水线（单日或 replay_range），成功后若 chain=True 则串联投递 monitor.daily。"""
        payload = job.payload
        account_id = str(payload.get("account_id") or "paper-main")
        mode_raw = str(payload.get("mode") or "forward")
        mode: Literal["forward", "replay"] = "replay" if mode_raw == "replay" else "forward"
        snapshot_id = str(payload["snapshot_id"]) if payload.get("snapshot_id") else None
        chain = bool(payload.get("chain", False))
        allow_sealed = bool(payload.get("allow_sealed_window", False))

        panel, eff_snap_id = await asyncio.to_thread(self._load_panel_for_date, snapshot_id)

        async with self._async_sf() as session:
            panel = await self._maybe_attach_alt_sentiment(session, panel)
            if "replay_start" in payload and "replay_end" in payload:
                actor = Principal(
                    user_id=str(payload.get("actor_id") or "usr_system"),
                    username="system",
                    display_name="System",
                    role="admin" if allow_sealed else "researcher",
                    auth_kind="api_key",
                )
                summaries = await self._paper.replay_range(
                    session,
                    account_id=account_id,
                    start_date=date.fromisoformat(str(payload["replay_start"])),
                    end_date=date.fromisoformat(str(payload["replay_end"])),
                    panel=panel,
                    snapshot_id=eff_snap_id,
                    actor=actor,
                    allow_sealed_window=allow_sealed,
                )
                await session.commit()
                return {
                    "mode": "replay",
                    "days": len(summaries),
                    "final_nav": summaries[-1].nav if summaries else 1.0,
                    "all_reconciled": all(s.reconciled for s in summaries),
                }

            td_str = str(payload.get("date") or datetime.now(CN_TZ).date().isoformat())
            td = date.fromisoformat(td_str)
            summary = await self._paper.run_day(
                session,
                account_id=account_id,
                trade_date=td,
                mode=mode,
                panel=panel,
                snapshot_id=eff_snap_id,
                job_id=job.id,
            )
            if chain:
                await enqueue_job_async(
                    session,
                    kind="monitor.daily",
                    payload={
                        "date": td_str,
                        "account_id": account_id,
                        "pipeline_run_id": summary.pipeline_run_id,
                    },
                    unique_key=f"monitor.daily:{account_id}:{td_str}",
                )
            await session.commit()

        _LOG.info(
            "worker.pipeline_daily.done",
            account_id=account_id,
            trade_date=summary.trade_date.isoformat(),
            status=summary.status,
            nav=summary.nav,
            reconciled=summary.reconciled,
        )
        return {
            "pipeline_run_id": summary.pipeline_run_id,
            "status": summary.status,
            "reused_idempotent": summary.reused_idempotent,
            "nav": summary.nav,
            "reconciled": summary.reconciled,
            "kill_switch_engaged": summary.kill_switch_engaged,
        }

    async def handle_monitor_daily(self, job: JobRecord) -> dict[str, Any]:
        """执行每日收盘 Monitor Graph，生成日报并投递 ops_action 待审批单。"""
        payload = job.payload
        td_str = str(payload.get("date") or datetime.now(CN_TZ).date().isoformat())
        td = date.fromisoformat(td_str)
        account_id = str(payload.get("account_id") or "paper-main")
        pl_id = str(payload["pipeline_run_id"]) if payload.get("pipeline_run_id") else None

        router = self._default_router()
        async with self._async_sf() as session:
            res = await self._monitor.run_daily_report(
                session,
                trade_date=td,
                account_id=account_id,
                router=router,
                pipeline_run_id=pl_id,
            )
            await session.commit()

        _LOG.info(
            "worker.monitor_daily.done",
            date=td_str,
            faithfulness_passed=res["faithfulness_passed"],
            approvals=len(res["approval_ids"]),
        )
        return {
            "trade_date": res["trade_date"],
            "faithfulness_passed": res["faithfulness_passed"],
            "alert_count": len(res["alert_keys"]),
            "approval_ids": res["approval_ids"],
        }

"""FastAPI 应用装配工厂与 OpenAPI 导出器（严守 R9：仅依赖 services / db / core）。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from alphapilot import __version__
from alphapilot.api.deps import AppContainer
from alphapilot.api.errors import register_exception_handlers
from alphapilot.api.middleware import CSRFMiddleware, RequestContextMiddleware
from alphapilot.api.routes import alt, approvals, auth, catalog, health, ops, runs
from alphapilot.core.settings import Settings, get_settings
from alphapilot.db.engine import create_async_engine_ap, make_async_session_factory
from alphapilot.db.event_hub import EventHub
from alphapilot.services.alt_query import AltQueryService
from alphapilot.services.approvals_pg import PgApprovalService
from alphapilot.services.auth import AuthService
from alphapilot.services.catalog import AdminService, BacktestsService, FactorsService, LLMUsageService
from alphapilot.services.ops import OpsQueryService
from alphapilot.services.paper_ab_query import PaperAbQueryService
from alphapilot.services.runs import RunsService


def _allowed_models_from_settings(settings: Settings) -> set[str] | None:
    """从 configs/llm.yaml 的原始配置段提取合法 `provider:model` 集合（不直接 import llm 层，遵守 R9）。"""
    providers = settings.llm.get("providers") if isinstance(settings.llm, dict) else None
    if not isinstance(providers, dict):
        return None
    allowed: set[str] = {"fake:scripted"}
    for pname, pcfg in providers.items():
        if not isinstance(pcfg, dict):
            continue
        models = pcfg.get("models")
        if isinstance(models, dict):
            for mname in models:
                allowed.add(f"{pname}:{mname}")
    return allowed


def create_app(
    settings: Settings | None = None,
    *,
    start_event_hub: bool = True,
) -> FastAPI:
    eff_settings = settings or get_settings()
    engine = create_async_engine_ap(
        eff_settings.database_url,
        pool_size=eff_settings.pg_pool_size,
        max_overflow=eff_settings.pg_max_overflow,
    )
    session_factory = make_async_session_factory(engine)
    event_hub = EventHub(eff_settings.database_url)

    container = AppContainer(
        settings=eff_settings,
        engine=engine,
        session_factory=session_factory,
        event_hub=event_hub,
        auth=AuthService(eff_settings),
        runs=RunsService(allowed_models=_allowed_models_from_settings(eff_settings)),
        approvals=PgApprovalService(),
        factors=FactorsService(),
        backtests=BacktestsService(),
        llm_usage=LLMUsageService(),
        admin=AdminService(),
        ops=OpsQueryService(eff_settings),
        alt=AltQueryService(),
        paper_ab=PaperAbQueryService(),
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if start_event_hub:
            await event_hub.start()
        try:
            yield
        finally:
            await event_hub.stop()
            await engine.dispose()

    app = FastAPI(
        title="AlphaPilot API",
        version=__version__,
        description="AI Agent 驱动、人工把关的 A 股量化研究与交易平台 API",
        lifespan=_lifespan,
    )
    app.state.container = container

    origins = [o.strip() for o in eff_settings.cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(RequestContextMiddleware)

    register_exception_handlers(app)

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(runs.router)
    app.include_router(approvals.router)
    app.include_router(catalog.router)
    app.include_router(ops.router)
    app.include_router(alt.router)

    return app


def export_openapi(out_path: Path | None = None) -> dict[str, Any]:
    """导出确定性排序的 OpenAPI JSON（供 M5 前端生成 TypeScript 类型）。"""
    app = create_app(start_event_hub=False)
    schema = app.openapi()
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return schema

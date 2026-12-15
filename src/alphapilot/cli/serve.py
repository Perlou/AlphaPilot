"""服务端启动命令：`ap serve` 与 `ap worker`（api.md §6、ROADMAP M4）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

import typer
import uvicorn

from alphapilot.api.app import create_app, export_openapi
from alphapilot.core.settings import get_settings
from alphapilot.db.engine import (
    create_async_engine_ap,
    create_sync_engine,
    make_async_session_factory,
    make_sync_session_factory,
)
from alphapilot.services.checkpointer import open_async_checkpointer
from alphapilot.worker.handlers import ResearchJobHandler
from alphapilot.worker.production import ProductionJobHandlers
from alphapilot.worker.runner import WorkerRunner


def cmd_serve(
    host: Annotated[str | None, typer.Option("--host", help="监听地址（默认读 AP_API_HOST）。")] = None,
    port: Annotated[int | None, typer.Option("--port", help="监听端口（默认读 AP_API_PORT）。")] = None,
    export_openapi_path: Annotated[
        Path | None, typer.Option("--export-openapi", help="仅导出 OpenAPI JSON 到指定路径后退出。")
    ] = None,
) -> None:
    """启动 FastAPI HTTP/SSE 服务。"""
    if export_openapi_path is not None:
        export_openapi(export_openapi_path)
        print(f"已导出 OpenAPI 规范到：{export_openapi_path}")
        return
    settings = get_settings()
    app = create_app(settings)
    uvicorn.run(
        app,
        host=host or settings.api_host,
        port=port or settings.api_port,
        log_level=settings.log_level.lower(),
    )


async def _run_worker_async(*, concurrency: int, enable_reaper: bool, once: bool) -> None:
    settings = get_settings()
    dsn = settings.tools_database_url or settings.database_url
    async_engine = create_async_engine_ap(dsn, pool_size=max(4, concurrency + 2))
    sync_engine = create_sync_engine(dsn, pool_size=max(4, concurrency + 2))
    async_sf = make_async_session_factory(async_engine)
    sync_sf = make_sync_session_factory(sync_engine)
    try:
        async with open_async_checkpointer(dsn, max_size=max(4, concurrency + 2)) as checkpointer:
            research_handler = ResearchJobHandler(
                settings=settings,
                async_sf=async_sf,
                sync_sf=sync_sf,
                checkpointer=checkpointer,
            )
            prod_handlers = ProductionJobHandlers(
                settings=settings,
                async_sf=async_sf,
            )
            runner = WorkerRunner(
                database_url=dsn,
                session_factory=async_sf,
                handlers={
                    "research.start": research_handler.handle,
                    "research.resume": research_handler.handle,
                    "data.update": prod_handlers.handle_data_update,
                    "pipeline.daily": prod_handlers.handle_pipeline_daily,
                    "monitor.daily": prod_handlers.handle_monitor_daily,
                },
                concurrency=concurrency,
                poll_interval_s=settings.worker_poll_interval_s,
                heartbeat_s=settings.worker_heartbeat_s,
                grace_s=float(settings.worker_grace_s),
                enable_reaper=enable_reaper,
                enable_scheduler=enable_reaper,
                health_host=settings.worker_health_host,
                health_port=0 if once else settings.worker_health_port,
                health_max_lag_s=settings.worker_health_max_lag_s,
            )
            if once:
                job = await runner.process_one()
                print(f"已处理任务：{job.id} ({job.kind})" if job is not None else "队列中无待处理任务")
            else:
                await runner.run_forever()
    finally:
        await async_engine.dispose()
        sync_engine.dispose()


def cmd_worker(
    concurrency: Annotated[int | None, typer.Option("--concurrency", "-c", help="最大并发任务数。")] = None,
    no_scheduler: Annotated[bool, typer.Option("--no-scheduler", help="禁用后台 reaper / 定时过期巡检。")] = False,
    once: Annotated[bool, typer.Option("--once", help="仅处理一个就绪任务后退出。")] = False,
) -> None:
    """启动异步任务队列 Worker。"""
    settings = get_settings()
    eff_c = concurrency if concurrency is not None else settings.worker_concurrency
    asyncio.run(_run_worker_async(concurrency=eff_c, enable_reaper=not no_scheduler, once=once))

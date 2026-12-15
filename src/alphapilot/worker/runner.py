"""异步任务队列 Worker 主循环（LISTEN jobs_new + SKIP LOCKED + 心跳 + 退避重试 + SIGTERM 优雅退出）。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import psycopg
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alphapilot.core.errors import AlphaPilotError
from alphapilot.db.engine import to_psycopg_dsn
from alphapilot.db.jobs import (
    JobRecord,
    claim_next_job,
    fail_job,
    heartbeat_job,
    requeue_graceful,
    succeed_job,
)
from alphapilot.worker.health import WorkerHealthServer, WorkerHealthSnapshot
from alphapilot.worker.reaper import ReaperService
from alphapilot.worker.scheduler import TradingScheduler

_LOG = structlog.get_logger(__name__)

JobHandlerFn = Callable[[JobRecord], Awaitable[dict[str, Any]]]


class WorkerRunner:
    """Postgres 任务队列异步 Worker。"""

    def __init__(
        self,
        *,
        database_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        handlers: dict[str, JobHandlerFn],
        worker_id: str | None = None,
        concurrency: int = 4,
        poll_interval_s: float = 5.0,
        heartbeat_s: float = 10.0,
        grace_s: float = 25.0,
        enable_reaper: bool = True,
        reaper_interval_s: float = 30.0,
        enable_scheduler: bool = False,
        health_host: str = "0.0.0.0",  # noqa: S104
        health_port: int = 0,
        health_max_lag_s: float = 30.0,
    ) -> None:
        self._dsn = to_psycopg_dsn(database_url, search_path="ap,public")
        self._sf = session_factory
        self._handlers = dict(handlers)
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._concurrency = max(1, concurrency)
        self._poll_interval_s = poll_interval_s
        self._heartbeat_s = heartbeat_s
        self._grace_s = grace_s
        self._enable_reaper = enable_reaper
        self._reaper_interval_s = reaper_interval_s
        self._reaper = ReaperService(session_factory)
        self._enable_scheduler = enable_scheduler
        self._scheduler = TradingScheduler(session_factory)
        self._health_host = health_host
        self._health_port = health_port
        self._health_max_lag_s = health_max_lag_s
        self._last_loop_tick = time.monotonic()

        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._sem = asyncio.Semaphore(self._concurrency)
        self._inflight: dict[int, asyncio.Task[None]] = {}

    @property
    def supported_kinds(self) -> Sequence[str]:
        return tuple(self._handlers.keys())

    def request_stop(self) -> None:
        self._stop.set()
        self._wake.set()

    async def check_health(self) -> WorkerHealthSnapshot:
        """评估当前 Worker 存活状态：主循环心跳在阈值内且 Postgres 可达。"""
        age_s = max(0.0, time.monotonic() - self._last_loop_tick)
        db_ok = True
        detail: str | None = None
        try:
            async with self._sf() as session:
                await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=2.0)
        except Exception as exc:
            db_ok = False
            detail = f"db_error: {exc}"

        tick_ok = age_s <= self._health_max_lag_s
        if not tick_ok and detail is None:
            detail = f"claim_loop_stale: {age_s:.1f}s > {self._health_max_lag_s:.1f}s"

        return WorkerHealthSnapshot(
            ok=db_ok and tick_ok and not self._stop.is_set(),
            worker_id=self.worker_id,
            inflight=len(self._inflight),
            last_tick_age_s=age_s,
            db_ok=db_ok,
            detail=detail,
        )

    async def process_one(self) -> JobRecord | None:
        """同步拉取并执行单个就绪任务（供测试与一次性排空队列使用）。"""
        async with self._sf() as session:
            job = await claim_next_job(session, worker_id=self.worker_id, kinds=self.supported_kinds)
            await session.commit()
        if job is None:
            return None
        await self._execute_job(job)
        return job

    async def _heartbeat_loop(self, job_id: int, target_task: asyncio.Task[Any]) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_s)
            async with self._sf() as session:
                alive = await heartbeat_job(session, job_id=job_id, worker_id=self.worker_id)
                await session.commit()
            if not alive:
                _LOG.warning("worker.lease_lost", worker_id=self.worker_id, job_id=job_id)
                target_task.cancel()
                return

    async def _mark_run_failed_if_dead(self, job: JobRecord, err_info: dict[str, Any]) -> None:
        run_id = job.payload.get("run_id")
        if not run_id or not job.kind.startswith("research."):
            return
        import json

        async with self._sf() as session:
            await session.execute(
                text(
                    """
                    UPDATE ap.research_runs
                       SET status = 'failed',
                           error = CAST(:err AS jsonb),
                           finished_at = coalesce(finished_at, now()),
                           version = version + 1,
                           updated_at = now()
                     WHERE id = :rid AND status NOT IN ('completed', 'cancelled')
                    """
                ),
                {"err": json.dumps(err_info, ensure_ascii=False, default=str), "rid": str(run_id)},
            )
            await session.commit()

    async def _execute_job(self, job: JobRecord) -> None:
        handler = self._handlers.get(job.kind)
        if handler is None:
            async with self._sf() as session:
                await fail_job(
                    session,
                    job_id=job.id,
                    worker_id=self.worker_id,
                    error={"type": "UnknownJobKind", "message": f"未注册处理器：{job.kind}"},
                    retryable=False,
                )
                await session.commit()
            return

        current = asyncio.current_task()
        hb_task = (
            asyncio.create_task(self._heartbeat_loop(job.id, current), name=f"hb-{job.id}")
            if current is not None
            else None
        )
        try:
            result = await handler(job)
            async with self._sf() as session:
                await succeed_job(session, job_id=job.id, worker_id=self.worker_id, result=result)
                await session.commit()
        except asyncio.CancelledError:
            async with self._sf() as session:
                await requeue_graceful(session, job_id=job.id, worker_id=self.worker_id)
                await session.commit()
            raise
        except Exception as exc:
            retryable = bool(getattr(exc, "retryable", False)) if isinstance(exc, AlphaPilotError) else False
            err_info = {"type": type(exc).__name__, "message": str(exc), "retryable": retryable}
            _LOG.exception("worker.job_failed", worker_id=self.worker_id, job_id=job.id, kind=job.kind)
            async with self._sf() as session:
                new_status = await fail_job(
                    session,
                    job_id=job.id,
                    worker_id=self.worker_id,
                    error=err_info,
                    retryable=retryable,
                )
                await session.commit()
            if new_status == "dead":
                await self._mark_run_failed_if_dead(job, err_info)
        finally:
            if hb_task is not None:
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task

    async def _listen_jobs_loop(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            try:
                conn = await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)
                try:
                    async with conn.cursor() as cur:
                        await cur.execute("LISTEN jobs_new")
                    backoff = 0.5
                    self._wake.set()
                    async for _notify in conn.notifies(timeout=2.0):
                        if self._stop.is_set():
                            break
                        self._wake.set()
                finally:
                    await conn.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.warning("worker.listen_error", error=str(exc), retry_in_s=backoff)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except TimeoutError:
                    backoff = min(backoff * 2.0, 10.0)

    async def _reaper_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._reaper.reap_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.warning("worker.reaper_error", error=str(exc))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._reaper_interval_s)

    def _spawn_job(self, job: JobRecord) -> None:
        async def _runner() -> None:
            try:
                await self._execute_job(job)
            finally:
                self._inflight.pop(job.id, None)
                self._sem.release()
                self._wake.set()

        self._inflight[job.id] = asyncio.create_task(_runner(), name=f"job-{job.id}")

    async def _shutdown_background(
        self,
        *,
        health_server: WorkerHealthServer | None,
        bg_tasks: Sequence[asyncio.Task[Any] | None],
    ) -> None:
        if health_server is not None:
            await health_server.close()
        for task in bg_tasks:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._inflight:
            _LOG.info("worker.draining", inflight=len(self._inflight), grace_s=self._grace_s)
            _done, pending = await asyncio.wait(self._inflight.values(), timeout=self._grace_s)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def run_forever(self, *, install_signals: bool = True) -> None:
        """启动 Worker 主循环，直到收到停止信号并优雅退出。"""
        if install_signals:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, self.request_stop)

        health_server: WorkerHealthServer | None = None
        if self._health_port > 0:
            health_server = WorkerHealthServer(
                host=self._health_host,
                port=self._health_port,
                check_fn=self.check_health,
            )
            await health_server.start()

        listen_task = asyncio.create_task(self._listen_jobs_loop(), name="worker-listen")
        reaper_task = asyncio.create_task(self._reaper_loop(), name="worker-reaper") if self._enable_reaper else None
        sched_task = (
            asyncio.create_task(self._scheduler.run_loop(self._stop), name="worker-scheduler")
            if self._enable_scheduler
            else None
        )

        self._last_loop_tick = time.monotonic()
        _LOG.info("worker.started", worker_id=self.worker_id, concurrency=self._concurrency)
        try:
            while not self._stop.is_set():
                self._last_loop_tick = time.monotonic()
                await self._sem.acquire()
                if self._stop.is_set():
                    self._sem.release()
                    break

                async with self._sf() as session:
                    job = await claim_next_job(session, worker_id=self.worker_id, kinds=self.supported_kinds)
                    await session.commit()
                self._last_loop_tick = time.monotonic()

                if job is not None:
                    self._spawn_job(job)
                    continue

                self._sem.release()
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=self._poll_interval_s)
        finally:
            await self._shutdown_background(
                health_server=health_server,
                bg_tasks=(listen_task, reaper_task, sched_task),
            )
            _LOG.info("worker.stopped", worker_id=self.worker_id)

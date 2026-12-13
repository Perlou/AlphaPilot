"""基于 Postgres LISTEN/NOTIFY 的进程内事件唤醒中枢（architecture.md §4.2、api.md §3）。

设计原则：
- NOTIFY 仅用于唤醒，不承载完整事件内容；每个订阅者使用 `asyncio.Queue(maxsize=1)`，
  满队时忽略新唤醒信号，慢消费者醒来后批量回表读取，天然具备背压且零丢事件。
- 独立 `psycopg.AsyncConnection`（autocommit=True）持续 LISTEN `run_events`、`run_status`、
  `notifications`；连接断开后按指数退避重连，重连成功时向所有订阅者广播一次唤醒以补齐间隙。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import structlog

from alphapilot.db.engine import to_psycopg_dsn

_LOG = structlog.get_logger(__name__)


class EventHub:
    """单连接 LISTEN 复用至进程内所有 SSE 订阅者。"""

    def __init__(
        self,
        database_url: str,
        *,
        channels: tuple[str, ...] = ("run_events", "run_status", "notifications"),
    ) -> None:
        self._dsn = to_psycopg_dsn(database_url, search_path="ap,public")
        self._channels = channels
        self._run_subs: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        self._notif_subs: set[asyncio.Queue[dict[str, Any]]] = set()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._listen_loop(), name="ap-event-hub")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def wait_ready(self, wait_s: float = 5.0) -> bool:
        try:
            async with asyncio.timeout(wait_s):
                await self._ready.wait()
            return True
        except TimeoutError:
            return False

    @asynccontextmanager
    async def subscribe_run(self, run_id: str) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        """订阅指定 run_id 的事件与状态变更（退出上下文自动清理）。"""
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        self._run_subs[run_id].add(q)
        try:
            yield q
        finally:
            subs = self._run_subs.get(run_id)
            if subs is not None:
                subs.discard(q)
                if not subs:
                    self._run_subs.pop(run_id, None)

    @asynccontextmanager
    async def subscribe_notifications(self) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        """订阅全局通知（审批、告警、run 状态等）。"""
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=16)
        self._notif_subs.add(q)
        try:
            yield q
        finally:
            self._notif_subs.discard(q)

    def _wake_queue(self, q: asyncio.Queue[dict[str, Any]], msg: dict[str, Any]) -> None:
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(msg)

    def dispatch(self, channel: str, payload_raw: str) -> None:
        """分发单条 NOTIFY（也可由单元测试直接调用）。"""
        try:
            data = json.loads(payload_raw) if payload_raw else {}
            if not isinstance(data, dict):
                data = {"raw": payload_raw}
        except json.JSONDecodeError:
            data = {"raw": payload_raw}

        if channel in ("run_events", "run_status"):
            run_id = str(data.get("r") or "")
            if run_id and run_id in self._run_subs:
                msg = {"channel": channel, **data}
                for q in list(self._run_subs[run_id]):
                    self._wake_queue(q, msg)
        elif channel == "notifications":
            msg = {"channel": channel, **data}
            for q in list(self._notif_subs):
                self._wake_queue(q, msg)

    def _broadcast_resync(self) -> None:
        for subs in list(self._run_subs.values()):
            for q in list(subs):
                self._wake_queue(q, {"channel": "resync"})

    async def _listen_loop(self) -> None:
        backoff = 0.5
        while not self._stop_event.is_set():
            try:
                conn = await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)
                try:
                    async with conn.cursor() as cur:
                        for ch in self._channels:
                            await cur.execute(f"LISTEN {ch}")
                    self._ready.set()
                    self._broadcast_resync()
                    backoff = 0.5
                    async for notify in conn.notifies(timeout=2.0):
                        if self._stop_event.is_set():
                            break
                        self.dispatch(notify.channel, notify.payload)
                finally:
                    await conn.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._ready.clear()
                _LOG.warning("event_hub.listen_error", error=str(exc), retry_in_s=backoff)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except TimeoutError:
                    backoff = min(backoff * 2.0, 10.0)

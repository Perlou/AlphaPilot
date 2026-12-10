"""MCP 外部会话与 interactive run 映射（tools-and-mcp.md §5.3–§5.4）。"""

from __future__ import annotations

import threading
from typing import Any, Literal

from alphapilot.core.clock import Clock
from alphapilot.core.ids import new_id
from alphapilot.core.manifest import run_manifest
from alphapilot.quant.research.splits import SampleSplit
from alphapilot.tools.context import Actor, BudgetView, ToolContext, ToolServices
from alphapilot.tools.memory_store import InMemoryStores, InteractiveRunRecord


class SessionRegistry:
    """将每个 MCP 会话（stdio 单会话 / HTTP Mcp-Session-Id）映射为独立的 interactive run。"""

    def __init__(
        self,
        *,
        stores: InMemoryStores,
        services: ToolServices,
        snapshot_id: str,
        split: SampleSplit,
        default_trial_budget: int = 20,
        horizon: int = 5,
        sample_every: int = 5,
        strict_redaction: bool = False,
        actor_resolver: Any = None,
    ) -> None:
        self._stores = stores
        self._services = services
        self._snapshot_id = snapshot_id
        self._split = split
        self._default_trial_budget = default_trial_budget
        self._horizon = horizon
        self._sample_every = sample_every
        self._strict_redaction = strict_redaction
        self._actor_resolver = actor_resolver
        self._lock = threading.Lock()
        self._sessions: dict[str, InteractiveRunRecord] = {}
        # 内存存储 stdio 模式自动创建本地用户（usr_<ULID>, admin）；不读取 AP_LOCAL_USER（spec v1.3.1）
        self._local_user_id: str = new_id("usr")

    @property
    def local_user_id(self) -> str:
        return self._local_user_id

    @property
    def clock(self) -> Clock:
        return self._stores.clock

    def _resolve_actor(self) -> Actor:
        if self._actor_resolver is not None:
            resolved = self._actor_resolver()
            if isinstance(resolved, Actor):
                return resolved
        return Actor(
            kind="mcp-client",
            id=f"mcp-client:stdio:{self._local_user_id}",
            roles=frozenset({"admin"}),
            api_key_id=None,
        )

    def _session_key(self, mcp_ctx: Any) -> str:
        if mcp_ctx is None:
            return "stdio:default"
        headers = getattr(mcp_ctx, "headers", None)
        if isinstance(headers, dict):
            sid = headers.get("mcp-session-id") or headers.get("Mcp-Session-Id")
            if sid:
                return f"http:{sid}"
        # mcp 2.3.0 中 ServerSession 按请求包装，底层的 _connection 在同一会话连接内恒定不变
        sess = getattr(mcp_ctx, "session", None)
        if sess is not None:
            conn = getattr(sess, "_connection", None)
            if conn is not None:
                return f"conn:{id(conn)}"
            return f"session:{id(sess)}"
        return "stdio:default"

    def get_or_create_run(self, session_key: str, actor: Actor) -> InteractiveRunRecord:
        with self._lock:
            existing = self._sessions.get(session_key)
            if existing is not None:
                return existing
            run_id = new_id("run")
            rec = InteractiveRunRecord(
                run_id=run_id,
                kind="interactive",
                goal=f"MCP interactive session ({actor.id})",
                actor_id=actor.id,
                snapshot_id=self._snapshot_id,
                max_trials=self._default_trial_budget,
                status="running",
                created_at=self._stores.clock.now_utc(),
            )
            self._sessions[session_key] = rec
            self._stores.register_run(rec)
            return rec

    def tool_context(
        self,
        mcp_ctx: Any,
        *,
        profile: Literal["research", "ops"],
    ) -> ToolContext:
        actor = self._resolve_actor()
        skey = self._session_key(mcp_ctx)
        run = self.get_or_create_run(skey, actor)
        used, limit = self._stores.ledger.run_usage(run.run_id)
        return ToolContext(
            run_id=run.run_id,
            actor=actor,
            profile=profile,
            snapshot_id=self._snapshot_id,
            split=self._split,
            budget=BudgetView(trials_max=limit, trials_used=used),
            ledger=self._stores.ledger,
            clock=self._stores.clock,
            services=self._services,
            horizon=self._horizon,
            sample_every=self._sample_every,
            strict_redaction=self._strict_redaction,
            session_id=skey,
            node=f"mcp:{profile}",
        )

    def close_session(self, session_key: str) -> InteractiveRunRecord | None:
        with self._lock:
            rec = self._sessions.get(session_key)
            if rec is None or rec.status == "completed":
                return rec
            rec.status = "completed"
            rec.completed_at = self._stores.clock.now_utc()
            rec.manifest = run_manifest(
                {
                    "run_id": rec.run_id,
                    "kind": rec.kind,
                    "snapshot_id": rec.snapshot_id,
                    "split_id": self._split.split_id,
                    "max_trials": rec.max_trials,
                },
                extra={"actor_id": rec.actor_id},
            )
            return rec

    def close_all(self) -> list[InteractiveRunRecord]:
        with self._lock:
            keys = list(self._sessions.keys())
        closed: list[InteractiveRunRecord] = []
        for k in keys:
            rec = self.close_session(k)
            if rec is not None:
                closed.append(rec)
        return closed

    def list_runs(self) -> list[InteractiveRunRecord]:
        with self._lock:
            return list(self._sessions.values())

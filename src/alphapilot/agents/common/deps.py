"""Agent 节点依赖容器（NodeDeps）与取消令牌（agents.md §0.1–§0.2）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Protocol

from alphapilot.core.clock import Clock, SystemClock
from alphapilot.core.errors import AlphaPilotError
from alphapilot.llm.config import LLMConfig
from alphapilot.llm.router import LLMRouter
from alphapilot.tools.context import (
    Actor,
    ApprovalReader,
    AuditSink,
    BacktestRepository,
    BudgetView,
    EventSink,
    FactorRepository,
    ToolContext,
    ToolServices,
)
from alphapilot.tools.gateway import InProcessGateway
from alphapilot.tools.ledger import TrialLedger


class StoresBundle(Protocol):
    """Research Graph 所需的仓储协议集合（内存实现与 Postgres 实现均满足）。"""

    @property
    def ledger(self) -> TrialLedger: ...

    @property
    def approvals(self) -> ApprovalReader: ...

    @property
    def factors(self) -> FactorRepository: ...

    @property
    def backtests(self) -> BacktestRepository: ...

    @property
    def events(self) -> EventSink: ...

    @property
    def audit(self) -> AuditSink: ...


class RunCancelled(AlphaPilotError):
    """研究 run 已被取消，节点边界立即中止执行。"""

    retryable: bool = False


class CancelToken(Protocol):
    def is_cancelled(self, run_id: str) -> bool: ...

    def raise_if_cancelled(self, run_id: str) -> None: ...


class NeverCancel:
    """默认永不取消令牌（单测/CLI 本地模式）。"""

    def is_cancelled(self, run_id: str) -> bool:  # noqa: ARG002
        return False

    def raise_if_cancelled(self, run_id: str) -> None:  # noqa: ARG002
        return None


class InMemoryCancelToken:
    """内存版可触发取消令牌。"""

    def __init__(self) -> None:
        self._cancelled: set[str] = set()

    def cancel(self, run_id: str) -> None:
        self._cancelled.add(run_id)

    def is_cancelled(self, run_id: str) -> bool:
        return run_id in self._cancelled

    def raise_if_cancelled(self, run_id: str) -> None:
        if run_id in self._cancelled:
            raise RunCancelled(f"研究 run {run_id} 已被取消")


@dataclass
class NodeDeps:
    """通过闭包注入所有 Research Graph 节点的依赖（绝不进入 LangGraph State/Checkpoint）。"""

    gateway: InProcessGateway
    router: LLMRouter
    stores: StoresBundle
    services: ToolServices
    split_obj: Any  # quant.research.splits.SampleSplit（由组合根注入，保持 agents 不 import quant，遵守 R6）
    snapshot_id: str
    llm_cfg: LLMConfig
    clock: Clock = field(default_factory=SystemClock)
    cancel_token: CancelToken = field(default_factory=NeverCancel)
    known_biases: list[str] = field(default_factory=list)
    is_synthetic: bool = True
    n_symbols: int = 0
    date_start: str = ""
    date_end: str = ""
    cutoff_override: date | None = None
    strict_redaction: bool = False
    alt_fields_available: tuple[str, ...] = ()
    # 供崩溃恢复检测某节点是否曾执行过
    _node_attempts: dict[tuple[str, str], int] = field(default_factory=dict)

    def next_attempt(self, run_id: str, node: str) -> tuple[int, bool]:
        key = (run_id, node)
        prev = self._node_attempts.get(key, 0)
        self._node_attempts[key] = prev + 1
        return prev + 1, prev > 0

    def tool_ctx(
        self,
        *,
        run_id: str,
        node: str,
        profile: Literal["research", "ops", "internal"],
        horizon: int = 5,
        sample_every: int = 5,
        holdout_limit: int = 2,
        holdout_corr_threshold: float = 0.95,
        idempotency_key: str | None = None,
        extra_approval_payload: dict[str, Any] | None = None,
    ) -> ToolContext:
        used, limit = self.stores.ledger.run_usage(run_id)
        return ToolContext(
            run_id=run_id,
            actor=Actor(kind="agent", id=f"agent:{node}", roles=frozenset({"researcher"})),
            profile=profile,
            snapshot_id=self.snapshot_id,
            split=self.split_obj,
            budget=BudgetView(
                trials_max=limit,
                trials_used=used,
                llm_usd_max=self.router.accounting.budget.run_usd,
                llm_usd_used=self.router.accounting.run_spent(run_id),
            ),
            ledger=self.stores.ledger,
            clock=self.clock,
            services=self.services,
            idempotency_key=idempotency_key,
            horizon=horizon,
            sample_every=sample_every,
            holdout_limit=holdout_limit,
            holdout_corr_threshold=holdout_corr_threshold,
            strict_redaction=self.strict_redaction,
            node=node,
            extra_approval_payload=extra_approval_payload,
        )

    def emit(self, *, run_id: str, node: str, event_type: str, payload: dict[str, Any]) -> None:
        self.stores.events.emit(run_id=run_id, node=node, event_type=event_type, payload=payload)

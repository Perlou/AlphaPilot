"""统一 Agent 事件 Schema（agents.md §0.3、llm-router.md §10.2）。

`type` 仅允许 spec §5.6 列出的 7 种：
`node_start`、`node_end`、`llm`、`tool`、`interrupt`、`guardrail`、`error`。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

AgentEventType = Literal[
    "node_start",
    "node_end",
    "llm",
    "tool",
    "interrupt",
    "guardrail",
    "error",
]


class NodeStartPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    attempt: int = 1
    resumed: bool = False


class NodeEndPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    duration_ms: int = 0
    updates: list[str] = Field(default_factory=list)
    kind: str | None = None
    route: str | None = None
    rule: str | None = None


class LLMEventPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["call", "retry", "fallback", "budget_warn"]


class ToolEventPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    tool: str
    params_digest: str
    ok: bool
    counted_trial: bool = False
    trial_id: int | None = None
    duration_ms: int = 0
    warnings: list[str] = Field(default_factory=list)


class InterruptEventPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["enter", "resume"]
    gate: Literal["holdout", "register"]
    approval_id: str
    decision: str | None = None


class GuardrailEventPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str
    message: str
    severity: Literal["block", "warn"] = "block"
    tool: str | None = None


class ErrorEventPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    exc_type: str
    message: str = Field(max_length=500)
    handled: bool = False


class CoreEventRecord(BaseModel):
    """单条顺序递增的事件记录（M3 内存与 M4 Postgres 共用结构）。"""

    model_config = ConfigDict(extra="forbid")

    event_id: int
    run_id: str | None
    node: str
    event_type: AgentEventType
    payload: dict[str, Any]
    created_at: datetime


class CoreEventSink(Protocol):
    """事件写入端口（tools / llm / agents 共享，避免跨层依赖）。"""

    def emit(
        self,
        *,
        run_id: str | None,
        node: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None: ...


__all__ = [
    "AgentEventType",
    "CoreEventRecord",
    "CoreEventSink",
    "ErrorEventPayload",
    "GuardrailEventPayload",
    "InterruptEventPayload",
    "LLMEventPayload",
    "NodeEndPayload",
    "NodeStartPayload",
    "ToolEventPayload",
]

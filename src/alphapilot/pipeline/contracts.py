"""流水线契约、步骤日志与步骤持久化 Protocol（quant-core.md §14）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import pandas as pd

from alphapilot.core.errors import PipelineError
from alphapilot.core.ids import new_id
from alphapilot.quant.contracts import (
    DataSource,
    Executor,
    FactorEngine,
    Model,
    OrderPlanner,
    PortfolioConstructor,
    RebalanceOrder,
    check,
    validate_factor_frame,
    validate_orders,
    validate_scores,
    validate_weights,
)


@dataclass
class StepLog:
    """单个流水线步骤的执行记录。"""

    step: str
    status: Literal["OK", "FAIL", "SKIP"]
    seconds: float
    detail: str = ""


@dataclass
class PipelineResult:
    """5 步每日流水线的完整产出。"""

    as_of: pd.Timestamp
    orders: list[RebalanceOrder]
    target: pd.Series
    scores: pd.Series
    factors: pd.DataFrame
    current_weights: pd.Series
    prices: pd.Series
    equity: float
    steps: list[StepLog] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)

    def steps_frame(self) -> pd.DataFrame:
        return pd.DataFrame([s.__dict__ for s in self.steps])


class PipelineStore(Protocol):
    """流水线运行记录与步骤状态持久化接口（M1 用内存实现，M4 由 db 层注入 Postgres 实现）。"""

    def create_run(self, run_key: str, metadata: dict[str, Any]) -> str: ...

    def save_step(self, run_id: str, step: StepLog, artifact: Any = None) -> None: ...

    def get_completed_steps(self, run_id: str) -> dict[str, Any]: ...

    def finish_run(self, run_id: str, status: str, summary: dict[str, Any] | None = None) -> None: ...


class InMemoryPipelineStore:
    """内存版 PipelineStore（用于 M1、CLI 与单元测试，ID 采用 pl_<ULID>）。"""

    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.steps: dict[str, list[StepLog]] = {}
        self.artifacts: dict[str, dict[str, Any]] = {}
        self._key_to_id: dict[str, str] = {}

    def create_run(self, run_key: str, metadata: dict[str, Any]) -> str:
        if run_key in self._key_to_id:
            return self._key_to_id[run_key]
        run_id = new_id("pl")
        self._key_to_id[run_key] = run_id
        self.runs[run_id] = {"id": run_id, "run_key": run_key, "status": "running", "metadata": dict(metadata)}
        self.steps[run_id] = []
        self.artifacts[run_id] = {}
        return run_id

    def save_step(self, run_id: str, step: StepLog, artifact: Any = None) -> None:
        self.steps.setdefault(run_id, []).append(step)
        if step.status == "OK" and artifact is not None:
            self.artifacts.setdefault(run_id, {})[step.step] = artifact

    def get_completed_steps(self, run_id: str) -> dict[str, Any]:
        return dict(self.artifacts.get(run_id, {}))

    def finish_run(self, run_id: str, status: str, summary: dict[str, Any] | None = None) -> None:
        if run_id in self.runs:
            self.runs[run_id]["status"] = status
            if summary is not None:
                self.runs[run_id]["summary"] = dict(summary)


__all__ = [
    "DataSource",
    "Executor",
    "FactorEngine",
    "InMemoryPipelineStore",
    "Model",
    "OrderPlanner",
    "PipelineError",
    "PipelineResult",
    "PipelineStore",
    "PortfolioConstructor",
    "RebalanceOrder",
    "StepLog",
    "check",
    "validate_factor_frame",
    "validate_orders",
    "validate_scores",
    "validate_weights",
]

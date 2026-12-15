"""Monitor Graph 状态、Schema 与端口协议定义（agents.md §8.2–§8.5）。

遵循 L0 / R6：本模块不依赖 db / services / quant / data / trading。
"""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Protocol, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from alphapilot.llm.router import LLMRouter

EvidenceKind = Literal[
    "nav",
    "positions",
    "reconcile",
    "exec",
    "alert",
    "factor_ic",
    "psi",
    "sector",
    "pipeline",
    "data_quality",
    "alt_sentiment",
    "killswitch",
]


def evidence_placeholder_key(evidence_id: str) -> str:
    """将 evidence_id（如 ev:nav:2026-11-06）规范化为占位符 ID（如 nav_2026-11-06）。"""
    raw = evidence_id[3:] if evidence_id.startswith("ev:") else evidence_id
    return re.sub(r"[^A-Za-z0-9_\-]", "_", raw)


class Evidence(BaseModel):
    """监控采集到的单条结构化证据（agents.md §8.2）。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    kind: EvidenceKind
    subject: str
    as_of: str
    values: dict[str, float | str | bool | None]
    source: str


class Cause(BaseModel):
    """单条根因推断（必须引用真实存在的 evidence_ids）。"""

    model_config = ConfigDict(extra="forbid")

    cause: str = Field(max_length=200)
    likelihood: Literal["low", "medium", "high"]
    evidence_ids: list[str] = Field(min_length=1)


class Diagnosis(BaseModel):
    """针对单条告警的诊断结论。"""

    model_config = ConfigDict(extra="forbid")

    alert_key: str
    causes: list[Cause] = Field(min_length=1, max_length=3)
    data_gaps: list[str] = Field(default_factory=list, max_length=3)


class DiagnosisSet(BaseModel):
    """LLM monitor 角色 diagnose 节点的结构化输出。"""

    model_config = ConfigDict(extra="forbid")

    diagnoses: list[Diagnosis] = Field(default_factory=list)


# ---------- 6 种白名单运维动作（agents.md §8.4，严禁包含 release_kill_switch / resume_strategy）----------


class PauseStrategy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["pause_strategy"] = "pause_strategy"
    strategy_version_id: str
    scope: Literal["new_orders", "all"] = "new_orders"


class RetireFactor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["retire_factor"] = "retire_factor"
    factor_name: str


class RerunDataUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["rerun_data_update"] = "rerun_data_update"
    date: str
    source: Literal["auto", "eastmoney", "sina"] = "auto"


class RerunPipeline(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["rerun_pipeline"] = "rerun_pipeline"
    date: str


class ReduceGross(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["reduce_gross"] = "reduce_gross"
    target_gross: float = Field(ge=0.2, le=0.95)


class NoAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["no_action"] = "no_action"


OpsAction = Annotated[
    PauseStrategy | RetireFactor | RerunDataUpdate | RerunPipeline | ReduceGross | NoAction,
    Field(discriminator="action"),
]


class OpsProposal(BaseModel):
    """单条待审批运维建议。"""

    model_config = ConfigDict(extra="forbid")

    params: OpsAction
    rationale: str = Field(max_length=300)
    evidence_ids: list[str] = Field(min_length=1)
    addresses_alerts: list[str] = Field(default_factory=list)
    urgency: Literal["today", "this_week", "watch"] = "watch"


class ProposalSet(BaseModel):
    """LLM monitor 角色 propose 节点的结构化输出。"""

    model_config = ConfigDict(extra="forbid")

    proposals: list[OpsProposal] = Field(default_factory=list, max_length=5)


class MonitorReportDraft(BaseModel):
    """LLM monitor 角色 report 节点的日报模板输出（所有数字必须使用 {{ev:...}} 占位符）。"""

    model_config = ConfigDict(extra="forbid")

    markdown_template: str


@dataclass
class MonitorCollection:
    """collect 节点从底层数据端口一次采集的完整上下文快照。"""

    evidence: list[Evidence] = field(default_factory=list)
    alert_keys: list[str] = field(default_factory=list)
    kill_switch_active: bool = False
    production_factors: set[str] = field(default_factory=set)
    valid_trading_dates: set[str] = field(default_factory=set)
    recent_diagnosis_codes: list[str] = field(default_factory=list)
    untrusted_alt_context: list[dict[str, Any]] = field(default_factory=list)


class MonitorDataPort(Protocol):
    """Monitor Graph 依赖的外部数据与待审批写入端口（由 services/monitor.py 实现）。"""

    async def collect(self, *, as_of: str, account: str, strategy_version_id: str) -> MonitorCollection: ...

    async def submit_ops_proposal(
        self,
        *,
        action: str,
        fingerprint: str,
        payload: dict[str, Any],
        as_of: str,
    ) -> str | None:
        """写入一条 pending 的 ops_action 审批单；若同指纹已有 pending 审批则返回 None。"""
        ...

    async def record_guardrail(self, *, thread_id: str, code: str, message: str, detail: dict[str, Any]) -> None: ...


@dataclass
class MonitorDeps:
    """Monitor Graph 节点依赖包。"""

    router: LLMRouter | None
    data_port: MonitorDataPort


class MonitorState(TypedDict):
    """Monitor Graph 状态（agents.md §8.2）。"""

    run_id: str
    as_of: str
    account: str
    strategy_version_id: str
    evidence: list[Evidence]
    alert_keys: list[str]
    kill_switch_active: bool
    production_factors: list[str]
    valid_trading_dates: list[str]
    recent_diagnosis_codes: list[str]
    untrusted_alt_context: list[dict[str, Any]]
    diagnoses: list[Diagnosis]
    proposals: list[OpsProposal]
    approval_ids: list[str]
    report_template: str | None
    report_md: str | None
    faithfulness_passed: bool
    faithfulness_issues: list[str]
    report_rewrites: int
    status: Literal["running", "completed", "failed"]
    errors: Annotated[list[str], operator.add]

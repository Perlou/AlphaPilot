"""Research Graph State 与配置/卡片/恢复模型（agents.md §1.2 & §5.2–§5.3）。"""

from __future__ import annotations

import operator
from enum import StrEnum
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from alphapilot.llm.schemas import Family


class RunStatus(StrEnum):
    queued = "queued"
    running = "running"
    awaiting_approval = "awaiting_approval"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class RunOutcome(StrEnum):
    registered = "registered"
    holdout_failed = "holdout_failed"
    negative_budget = "negative_budget"
    negative_exhausted = "negative_exhausted"
    holdout_declined = "holdout_declined"
    register_declined = "register_declined"
    llm_unavailable = "llm_unavailable"


class ResearchSplit(BaseModel):
    """研究切分配置快照（只存在于 cfg 中，永不进入 planner/coder/critic 上下文）。"""

    model_config = ConfigDict(extra="forbid")

    split_id: str
    is_start: str
    is_end: str
    embargo_days: int
    holdout_start: str
    holdout_end: str
    holdout_window_id: str
    data_end: str = ""


class TrialBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_trials: int = 14
    max_llm_usd: float = 0.50
    report_reserve_usd: float = 0.05


class CriticThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    coverage_min: float = 0.6
    max_abs_corr: float = 0.7
    p_holm_max: float = 0.05
    q_bh_max: float = 0.10
    dsr_min: float = 0.95
    turnover_max: float = 0.5
    sector_share_max: float = 0.5


class ResearchCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    splits: ResearchSplit
    horizon: int = 5
    sample_every: int = 5
    k_hypotheses: int = 3
    budget: TrialBudget = Field(default_factory=TrialBudget)
    holdout_limit: int = 2
    target_candidates: int = 2
    max_variants_per_hypothesis: int = 2
    max_plan_rounds: int = 2
    max_repairs: int = 2
    holdout_corr_threshold: float = 0.95
    approval_ttl_hours: int = 168
    critic: CriticThresholds = Field(default_factory=CriticThresholds)
    llm_overrides: dict[str, str] = Field(default_factory=dict)
    kind: Literal["research", "interactive"] = "research"


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hid: int
    statement: str = Field(max_length=200)
    rationale: str = Field(max_length=600)
    family: Family
    expected_sign: Literal[1, -1]
    plan_round: int = 0
    status: Literal["pending", "testing", "candidate", "failed"] = "pending"
    n_variants: int = 0
    trial_ids: list[int] = Field(default_factory=list)
    fail_reasons: list[str] = Field(default_factory=list)


class DraftExpr(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hid: int
    variant: int = 0
    expr: str = ""
    explanation: str = ""
    repair_count: int = 0
    last_error: str | None = None
    valid: bool | None = None
    canonical_hash: str | None = None
    duplicate_of: int | None = None


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    trial_id: int
    hid: int
    expr: str
    canonical_hash: str
    ic: float
    icir: float
    t: float
    p: float
    n_periods: int
    ic_h1: float
    ic_h2: float
    coverage: float
    lookahead_ok: bool
    max_corr: float
    max_corr_with: str | None = None
    turnover: float | None = None
    sector_share: float | None = None
    p_holm: float
    q_bh: float
    dsr: float
    ledger_n: int
    hard_fail: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    critic_comment: str = ""

    @property
    def eligible(self) -> bool:
        return not self.hard_fail


class HoldoutResultItem(BaseModel):
    """单条留出集评估结果（只存在 state.holdout_results / FactStore，绝不进入 Candidate 或 planner/coder）。"""

    model_config = ConfigDict(extra="forbid")

    key: str
    trial_id: int
    is_trial_id: int
    canonical_hash: str
    ic: float
    icir: float
    t: float
    p: float
    p_holm: float
    n_periods: int
    verdict: Literal["consistent", "weak", "reversed"]
    evidence_level: Literal["PSEUDO_OOS"] = "PSEUDO_OOS"
    contamination: Literal["full", "partial", "none", "unknown"] = "unknown"


class CandidateCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_key: str
    expr: str
    canonical_hash: str
    suggested_name: str | None = None
    hypothesis: dict[str, Any]
    is_metrics: dict[str, Any]
    p_holm: float
    q_bh: float
    dsr: float
    n_trials_global: int
    ledger_watermark: int
    max_corr: dict[str, Any]
    lookahead_ok: bool
    hard_fail: list[str]
    warnings: list[str]
    approvable: bool
    critic_comment: str
    evidence_level: Literal["IS"] = "IS"
    trial_id: int


class InterruptPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gate: Literal["holdout", "register"]
    run_id: str
    goal: str
    holdout_limit: int | None = None
    snapshot: dict[str, Any]
    contamination: dict[str, Any]
    budget: dict[str, Any]
    candidates: list[CandidateCard]
    report_md: str | None = None
    holdout_results: list[dict[str, Any]] | None = None
    expires_at: str


class ResumePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    approval_id: str
    gate: Literal["holdout", "register"]
    decision: Literal["approve", "reject", "expire"]
    selected: list[str] = Field(default_factory=list)
    names: dict[str, str] | None = None
    decided_by: str
    reason: str = Field(min_length=1)


CriticRoute = Literal["revise", "next_hypothesis", "replan", "gate_holdout", "report"]


class ResearchState(TypedDict):
    # spec §5.4 核心字段
    run_id: str
    goal: str
    cfg: ResearchCfg
    hypotheses: list[Hypothesis]
    cursor: int
    draft: DraftExpr | None
    trial_ids: Annotated[list[int], operator.add]
    candidates: list[Candidate]
    budget_used: int
    llm_cost_usd: float
    approvals: dict[str, str]
    holdout_trial_ids: list[int]
    backtest_ids: list[str]
    report_md: str | None
    faithfulness_issues: list[str]
    status: RunStatus
    errors: Annotated[list[str], operator.add]
    # 路由与运行期辅助字段
    plan_round: int
    route: CriticRoute | None
    report_template: str | None
    report_rewrites: int
    ledger_watermark: int
    outcome: RunOutcome | None
    # 供 holdout / backtest / report 内部衔接（绝不进入 planner/coder/critic 上下文）
    holdout_results: list[HoldoutResultItem]
    holdout_skipped: list[dict[str, Any]]
    holdout_declined_reason: str | None
    gate_next: str | None
    faithfulness_next: str | None
    plan_next: str | None
    code_next: str | None
    validate_next: str | None
    llm_steps: dict[str, int]


def initial_research_state(
    *,
    run_id: str,
    goal: str,
    cfg: ResearchCfg,
) -> ResearchState:
    return ResearchState(
        run_id=run_id,
        goal=goal,
        cfg=cfg,
        hypotheses=[],
        cursor=0,
        draft=None,
        trial_ids=[],
        candidates=[],
        budget_used=0,
        llm_cost_usd=0.0,
        approvals={},
        holdout_trial_ids=[],
        backtest_ids=[],
        report_md=None,
        faithfulness_issues=[],
        status=RunStatus.running,
        errors=[],
        plan_round=0,
        route=None,
        report_template=None,
        report_rewrites=0,
        ledger_watermark=0,
        outcome=None,
        holdout_results=[],
        holdout_skipped=[],
        holdout_declined_reason=None,
        gate_next=None,
        faithfulness_next=None,
        plan_next=None,
        code_next=None,
        validate_next=None,
        llm_steps={},
    )

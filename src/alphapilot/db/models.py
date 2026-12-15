"""SQLAlchemy 2 ORM 模型定义（完全对齐 docs/design/data-model.md §2）。

全部业务表位于 `ap` schema；LangGraph checkpoint 表由 AsyncPostgresSaver 在 `lg` schema 独立管理。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Double,
    Enum,
    ForeignKey,
    Identity,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    SmallInteger,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(schema="ap", naming_convention=NAMING_CONVENTION)


# ---------- 公共 Postgres 枚举（data-model.md §2.0）----------
USER_ROLE_ENUM = Enum("researcher", "approver", "admin", name="user_role", schema="ap", create_type=False)
RUN_KIND_ENUM = Enum("research", "interactive", name="run_kind", schema="ap", create_type=False)
RUN_STATUS_ENUM = Enum(
    "queued",
    "running",
    "awaiting_approval",
    "completed",
    "failed",
    "cancelled",
    name="run_status",
    schema="ap",
    create_type=False,
)
RUN_OUTCOME_ENUM = Enum(
    "registered",
    "holdout_declined",
    "holdout_failed",
    "register_declined",
    "negative_budget",
    "negative_exhausted",
    "llm_unavailable",
    name="run_outcome",
    schema="ap",
    create_type=False,
)
TRIAL_WINDOW_ENUM = Enum("IS", "HOLDOUT", "RESERVED", name="trial_window", schema="ap", create_type=False)
EVIDENCE_LEVEL_ENUM = Enum("IS", "PSEUDO_OOS", "TRUE_OOS", name="evidence_level", schema="ap", create_type=False)
TRIAL_STATUS_ENUM = Enum("ok", "error", name="trial_status", schema="ap", create_type=False)
TRIAL_POOL_ENUM = Enum("normal", "post_gate", name="trial_pool", schema="ap", create_type=False)
FACTOR_KIND_ENUM = Enum("builtin", "dsl", name="factor_kind", schema="ap", create_type=False)
FACTOR_STATUS_ENUM = Enum(
    "draft",
    "candidate",
    "approved",
    "production",
    "retired",
    "rejected",
    name="factor_status",
    schema="ap",
    create_type=False,
)
APPROVAL_KIND_ENUM = Enum(
    "holdout",
    "register",
    "promote",
    "retire",
    "ops_action",
    name="approval_kind",
    schema="ap",
    create_type=False,
)
APPROVAL_STATUS_ENUM = Enum(
    "pending",
    "approved",
    "rejected",
    "expired",
    name="approval_status",
    schema="ap",
    create_type=False,
)
SUBJECT_TYPE_ENUM = Enum(
    "run",
    "factor",
    "strategy_version",
    "ops",
    name="subject_type",
    schema="ap",
    create_type=False,
)
SV_STATUS_ENUM = Enum("active", "paused", "superseded", name="sv_status", schema="ap", create_type=False)
EVENT_TYPE_ENUM = Enum(
    "node_start",
    "node_end",
    "llm",
    "tool",
    "interrupt",
    "guardrail",
    "error",
    name="event_type",
    schema="ap",
    create_type=False,
)
JOB_STATUS_ENUM = Enum(
    "queued",
    "running",
    "succeeded",
    "dead",
    "cancelled",
    name="job_status",
    schema="ap",
    create_type=False,
)
OMS_STATUS_ENUM = Enum(
    "SUBMITTING",
    "NOT_TRADED",
    "PART_TRADED",
    "ALL_TRADED",
    "CANCELLED",
    "REJECTED",
    name="oms_status",
    schema="ap",
    create_type=False,
)
DIRECTION_ENUM = Enum("LONG", "SHORT", name="direction", schema="ap", create_type=False)
PIPELINE_STATUS_ENUM = Enum(
    "queued",
    "running",
    "succeeded",
    "failed",
    "skipped_kill_switch",
    "skipped_paused",
    "skipped_data",
    name="pipeline_status",
    schema="ap",
    create_type=False,
)
ALERT_SEVERITY_ENUM = Enum("P0", "P1", "P2", "P3", name="alert_severity", schema="ap", create_type=False)
ALERT_STATUS_ENUM = Enum("open", "acked", "resolved", name="alert_status", schema="ap", create_type=False)


# ---------- §2.1 用户与认证 ----------
class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    username: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(USER_ROLE_ENUM, nullable=False, default="researcher")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.users.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    prefix: Mapped[str] = mapped_column(CHAR(8), unique=True, nullable=False)
    secret_sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    role: Mapped[str] = mapped_column(USER_ROLE_ENUM, nullable=False)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    daily_trial_cap: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RevokedToken(Base):
    __tablename__ = "revoked_tokens"

    jti: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.users.id"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    request_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    response_status: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------- §2.2 数据快照与切分 ----------
class DataSnapshot(Base):
    __tablename__ = "data_snapshots"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    content_hash: Mapped[str] = mapped_column(CHAR(64), unique=True, nullable=False)
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    universe_id: Mapped[str] = mapped_column(Text, nullable=False)
    manifest_path: Mapped[str] = mapped_column(Text, nullable=False)
    entries_count: Mapped[int] = mapped_column(Integer, nullable=False)
    n_symbols: Mapped[int] = mapped_column(Integer, nullable=False)
    date_min: Mapped[date] = mapped_column(Date, nullable=False)
    date_max: Mapped[date] = mapped_column(Date, nullable=False)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False)
    synthetic_symbols: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    known_biases: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    sources: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    quality: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.data_snapshots.id"), nullable=True)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Split(Base):
    __tablename__ = "splits"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    is_start: Mapped[date] = mapped_column(Date, nullable=False)
    is_end: Mapped[date] = mapped_column(Date, nullable=False)
    embargo_days: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    holdout_start: Mapped[date] = mapped_column(Date, nullable=False)
    holdout_end: Mapped[date] = mapped_column(Date, nullable=False)
    data_end: Mapped[date] = mapped_column(Date, nullable=False)
    holdout_window_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------- §2.3 研究任务 ----------
class ResearchRun(Base):
    __tablename__ = "research_runs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(RUN_KIND_ENUM, nullable=False, default="research")
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(RUN_STATUS_ENUM, nullable=False)
    outcome: Mapped[str | None] = mapped_column(RUN_OUTCOME_ENUM, nullable=True)
    thread_id: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    snapshot_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.data_snapshots.id"), nullable=False)
    cfg: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    split_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.splits.id"), nullable=False)
    max_trials: Mapped[int] = mapped_column(Integer, nullable=False)
    trials_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    post_gate_trials_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    post_gate_trials_max: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_llm_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    llm_cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=Decimal("0"))
    created_by: Mapped[str] = mapped_column(Text, ForeignKey("ap.users.id"), nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    api_key_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.api_keys.id"), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    manifest: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Hypothesis(Base):
    __tablename__ = "hypotheses"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    run_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=False)
    hid: Mapped[int] = mapped_column(Integer, nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    family: Mapped[str] = mapped_column(Text, nullable=False)
    expected_sign: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    plan_round: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    fail_reasons: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    llm_call_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ResearchReport(Base):
    __tablename__ = "research_reports"

    run_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.research_runs.id"), primary_key=True)
    markdown_template: Mapped[str] = mapped_column(Text, nullable=False)
    markdown_rendered: Mapped[str] = mapped_column(Text, nullable=False)
    facts: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    faithfulness_passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    faithfulness_issues: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    rewrites: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------- §2.4 trials（只追加）----------
class Trial(Base):
    __tablename__ = "trials"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=True)
    hypothesis_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.hypotheses.id"), nullable=True)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    api_key_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.api_keys.id"), nullable=True)
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    window: Mapped[str] = mapped_column(TRIAL_WINDOW_ENUM, nullable=False)
    range_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    range_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    split_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.splits.id"), nullable=False)
    holdout_window_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    approval_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.approvals.id"), nullable=True)
    parent_trial_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.trials.id"), nullable=True)
    expr: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_expr: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_hash: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    canonical_version: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    snapshot_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.data_snapshots.id"), nullable=False)
    horizon: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    sample_every: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column(TRIAL_STATUS_ENUM, nullable=False)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    ic: Mapped[float | None] = mapped_column(Double, nullable=True)
    icir: Mapped[float | None] = mapped_column(Double, nullable=True)
    t_stat: Mapped[float | None] = mapped_column(Double, nullable=True)
    p_value: Mapped[float | None] = mapped_column(Double, nullable=True)
    n_periods: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ic_h1: Mapped[float | None] = mapped_column(Double, nullable=True)
    ic_h2: Mapped[float | None] = mapped_column(Double, nullable=True)
    coverage: Mapped[float | None] = mapped_column(Double, nullable=True)
    lookahead_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    max_corr: Mapped[float | None] = mapped_column(Double, nullable=True)
    max_corr_with: Mapped[str | None] = mapped_column(Text, nullable=True)
    turnover: Mapped[float | None] = mapped_column(Double, nullable=True)
    sr: Mapped[float | None] = mapped_column(Double, nullable=True)
    skew: Mapped[float | None] = mapped_column(Double, nullable=True)
    kurt: Mapped[float | None] = mapped_column(Double, nullable=True)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    evidence_level: Mapped[str] = mapped_column(EVIDENCE_LEVEL_ENUM, nullable=False)
    contamination: Mapped[str | None] = mapped_column(Text, nullable=True)
    pool: Mapped[str] = mapped_column(TRIAL_POOL_ENUM, nullable=False, default="normal")
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class HypothesisTrial(Base):
    __tablename__ = "hypothesis_trials"

    hypothesis_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("ap.hypotheses.id"), primary_key=True)
    trial_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("ap.trials.id"), primary_key=True)
    reused: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------- §2.5 因子与生命周期 ----------
class Factor(Base):
    __tablename__ = "factors"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(FACTOR_KIND_ENUM, nullable=False)
    expr: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_hash: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    canonical_version: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    family: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(FACTOR_STATUS_ENUM, nullable=False, default="draft")
    origin_run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=True)
    origin_trial_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.trials.id"), nullable=True)
    holdout_trial_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.trials.id"), nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.data_snapshots.id"), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    production_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class FactorEvent(Base):
    __tablename__ = "factor_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    factor_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("ap.factors.id"), nullable=False)
    event: Mapped[str] = mapped_column(Text, nullable=False)
    from_status: Mapped[str | None] = mapped_column(FACTOR_STATUS_ENUM, nullable=True)
    to_status: Mapped[str] = mapped_column(FACTOR_STATUS_ENUM, nullable=False)
    approval_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.approvals.id"), nullable=True)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------- §2.6 审批 ----------
class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(APPROVAL_KIND_ENUM, nullable=False)
    status: Mapped[str] = mapped_column(APPROVAL_STATUS_ENUM, nullable=False, default="pending")
    subject_type: Mapped[str] = mapped_column(SUBJECT_TYPE_ENUM, nullable=False)
    subject_id: Mapped[str] = mapped_column(Text, nullable=False)
    subject_run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=True)
    subject_factor_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.factors.id"), nullable=True)
    subject_strategy_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("ap.strategy_versions.id"), nullable=True
    )
    gate: Mapped[str | None] = mapped_column(Text, nullable=True)
    round: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    interrupt_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    action: Mapped[str | None] = mapped_column(Text, nullable=True)
    fingerprint: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    decision: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_by: Mapped[str] = mapped_column(Text, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    decided_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    self_approved: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class ApprovalItem(Base):
    __tablename__ = "approval_items"

    approval_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.approvals.id"), primary_key=True)
    item_no: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    trial_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.trials.id"), nullable=True)
    factor_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.factors.id"), nullable=True)
    canonical_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    hard_fail: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hard_fail_reasons: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    selected: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


# ---------- §2.7 策略版本与回测 ----------
class StrategyVersion(Base):
    __tablename__ = "strategy_versions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.strategy_versions.id"), nullable=True)
    factor_set: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    config_yaml: Mapped[str] = mapped_column(Text, nullable=False)
    config_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    approval_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.approvals.id"), nullable=True)
    status: Mapped[str] = mapped_column(SV_STATUS_ENUM, nullable=False, default="active")
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class StrategyVersionFactor(Base):
    __tablename__ = "strategy_version_factors"

    strategy_version_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.strategy_versions.id"), primary_key=True)
    factor_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("ap.factors.id"), primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)


class Backtest(Base):
    __tablename__ = "backtests"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=True)
    trial_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.trials.id"), nullable=True)
    strategy_version_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.strategy_versions.id"), nullable=True)
    window: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.data_snapshots.id"), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    config_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    nav_path: Mapped[str] = mapped_column(Text, nullable=False)
    nav_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    evidence_level: Mapped[str] = mapped_column(EVIDENCE_LEVEL_ENUM, nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------- §2.8 事件、LLM、队列 ----------
class AgentEvent(Base):
    __tablename__ = "agent_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=True)
    thread_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    node: Mapped[str | None] = mapped_column(Text, nullable=True)
    step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    type: Mapped[str] = mapped_column(EVENT_TYPE_ENUM, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    trace_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class LLMCall(Base):
    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    logical_call_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    attempt: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=True)
    thread_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    node: Mapped[str | None] = mapped_column(Text, nullable=True)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    model_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    mode: Mapped[str | None] = mapped_column(Text, nullable=True)
    thinking: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    effort: Mapped[str | None] = mapped_column(Text, nullable=True)
    endpoint: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens_cache_hit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens_cache_miss: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=Decimal("0"))
    price_version: Mapped[str] = mapped_column(Text, nullable=False)
    peak: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ts_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ts_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cache_key: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    fallback_from: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    finish_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_id: Mapped[str | None] = mapped_column(Text, nullable=True)


class LLMCache(Base):
    __tablename__ = "llm_cache"

    key: Mapped[str] = mapped_column(CHAR(64), primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    request_json: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    response_json: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    parsed_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    orig_cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LLMReservation(Base):
    __tablename__ = "llm_reservations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=True)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    est_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    pool: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TrialReservation(Base):
    __tablename__ = "trial_reservations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.research_runs.id"), nullable=False)
    api_key_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.api_keys.id"), nullable=True)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    pool: Mapped[str] = mapped_column(Text, nullable=False, default="explore")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(JOB_STATUS_ENUM, nullable=False, default="queued")
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=4)
    unique_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    locked_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---------- §2.9 模拟盘 ----------
class PaperAccount(Base):
    __tablename__ = "paper_accounts"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_version_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.strategy_versions.id"), nullable=False)
    initial_cash: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    cash: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    last_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    cost_model: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    pin_strategy_version: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PaperAbExperiment(Base):
    __tablename__ = "paper_ab_experiments"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    champion_account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), nullable=False)
    challenger_account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), nullable=False)
    champion_sv_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.strategy_versions.id"), nullable=False)
    challenger_sv_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.strategy_versions.id"), nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PipelineRun(Base):
    __tablename__ = "pipeline_runs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_version_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.strategy_versions.id"), nullable=False)
    snapshot_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.data_snapshots.id"), nullable=True)
    status: Mapped[str] = mapped_column(PIPELINE_STATUS_ENUM, nullable=False, default="queued")
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    manifest: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    job_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("ap.jobs.id"), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    client_order_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), nullable=False)
    pipeline_run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.pipeline_runs.id"), nullable=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(DIRECTION_ENUM, nullable=False)
    offset: Mapped[str] = mapped_column("offset", Text, nullable=False, default="")
    price: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    volume: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    traded: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    status: Mapped[str] = mapped_column(OMS_STATUS_ENUM, nullable=False, default="SUBMITTING")
    exchange_order_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    rebalance: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Trade(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), nullable=False)
    trade_id: Mapped[str] = mapped_column(Text, nullable=False)
    client_order_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.orders.client_order_id"), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(DIRECTION_ENUM, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    volume: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    fee: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    fee_breakdown: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OmsEvent(Base):
    __tablename__ = "oms_events"

    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), nullable=False)
    pipeline_run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.pipeline_runs.id"), nullable=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PositionDaily(Base):
    __tablename__ = "positions_daily"

    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    symbol: Mapped[str] = mapped_column(Text, primary_key=True)
    volume: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    yd_volume: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    avg_price: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    close_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    market_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    realized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=Decimal("0"))


class NavDaily(Base):
    __tablename__ = "nav_daily"

    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.paper_accounts.id"), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    cash: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    market_value: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    equity: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    nav: Mapped[float] = mapped_column(Double, nullable=False)
    bench_close: Mapped[float | None] = mapped_column(Double, nullable=True)
    bench_nav: Mapped[float | None] = mapped_column(Double, nullable=True)
    daily_ret: Mapped[float | None] = mapped_column(Double, nullable=True)
    fees: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=Decimal("0"))
    turnover: Mapped[float | None] = mapped_column(Double, nullable=True)
    n_positions: Mapped[int] = mapped_column(Integer, nullable=False)
    reconciled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    recon_diffs: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)


class KillSwitchState(Base):
    __tablename__ = "kill_switch_state"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    engaged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    engaged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    engaged_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    release_approval_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.approvals.id"), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


# ---------- §2.10 告警、日报、审计 ----------
class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(ALERT_SEVERITY_ENUM, nullable=False)
    status: Mapped[str] = mapped_column(ALERT_STATUS_ENUM, nullable=False, default="open")
    source: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    trade_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    acked_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DailyReport(Base):
    __tablename__ = "daily_reports"

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    pipeline_run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("ap.pipeline_runs.id"), nullable=True)
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    markdown: Mapped[str] = mapped_column(Text, nullable=False)
    facts: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    refs: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    faithfulness_passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    faithfulness_issues: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    chain_seq: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    request_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    prev_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True, nullable=False)


class AuditAnchor(Base):
    __tablename__ = "audit_anchors"

    anchored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True, server_default=func.now())
    chain_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    exported_to: Mapped[str] = mapped_column(Text, nullable=False)


class AltDocumentRow(Base):
    __tablename__ = "alt_documents"

    doc_id: Mapped[str] = mapped_column(Text, primary_key=True)
    doc_type: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timestamp_precision: Mapped[str] = mapped_column(Text, nullable=False, default="exact")
    effective_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AltChunkRow(Base):
    __tablename__ = "alt_chunks"

    chunk_id: Mapped[str] = mapped_column(Text, primary_key=True)
    doc_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.alt_documents.doc_id"), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    effective_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    symbol: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_type: Mapped[str] = mapped_column(Text, nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AltSentimentScoreRow(Base):
    __tablename__ = "alt_sentiment_scores"

    doc_id: Mapped[str] = mapped_column(Text, ForeignKey("ap.alt_documents.doc_id"), primary_key=True)
    scorer_id: Mapped[str] = mapped_column(Text, primary_key=True)
    score: Mapped[float] = mapped_column(Double, nullable=False)
    confidence: Mapped[float] = mapped_column(Double, nullable=False)
    event_tags: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    uses_llm: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    model_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    knowledge_cutoff: Mapped[date | None] = mapped_column(Date, nullable=True)
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

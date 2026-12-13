"""Internal profile 工具：holdout.evaluate、registry.register、ops.propose（绝不注册到 MCP）。"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from alphapilot.quant.dsl.evaluate import factor_ic
from alphapilot.quant.stats.ic import ic_stats
from alphapilot.tools.context import ToolContext
from alphapilot.tools.errors import ApprovalForbidden, ToolErrorCode, ToolFailure
from alphapilot.tools.guards import check_holdout_evaluate_guards, sanitize_text
from alphapilot.tools.ledger import TrialRecord
from alphapilot.tools.models import (
    ToolAnnotationsSpec,
    ToolErrorInfo,
    ToolMeta,
    ToolResult,
    ToolSpec,
    canonical_to_wire,
)

# ---------- 1. holdout.evaluate ----------


class HoldoutEvaluateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=64)
    canonical_hash: str = Field(min_length=12, max_length=64)


class HoldoutMetricsOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ic: float
    icir: float
    t: float
    p: float
    n_periods: int


class HoldoutEvaluateOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: int
    window: Literal["HOLDOUT"] = "HOLDOUT"
    metrics: HoldoutMetricsOut
    evidence_level: Literal["PSEUDO_OOS"] = "PSEUDO_OOS"
    contamination: Literal["full", "partial", "none", "unknown"]


def _compute_contamination(
    cutoff: date | None,
    holdout_start: date,
    holdout_end: date,
) -> Literal["full", "partial", "none", "unknown"]:
    if cutoff is None:
        return "unknown"
    if cutoff >= holdout_end:
        return "full"
    if cutoff >= holdout_start:
        return "partial"
    return "none"


def _run_holdout_evaluate(ctx: ToolContext, params: HoldoutEvaluateIn) -> ToolResult:
    # 幂等复用检查：同一 run 内同一 canonical_hash 的 holdout 直接复用
    idem_key = ctx.idempotency_key or f"run:{ctx.run_id}:ho:{params.canonical_hash}"
    existing_idem = ctx.ledger.find_by_idempotency_key(idem_key)
    if existing_idem is not None and existing_idem.metrics is not None:
        contam = existing_idem.contamination or "unknown"
        return ToolResult(
            ok=True,
            data={
                "trial_id": existing_idem.trial_id,
                "window": "HOLDOUT",
                "metrics": existing_idem.metrics,
                "evidence_level": "PSEUDO_OOS",
                "contamination": contam,
            },
            error=None,
            warnings=[],
            trial_id=existing_idem.trial_id,
            meta=ToolMeta(tool="holdout.evaluate", counted_trial=False),
        )

    # 先查找对应的 IS trial 拿表达式
    is_rec = ctx.ledger.find(
        canonical_hash=params.canonical_hash,
        snapshot_id=ctx.snapshot_id,
        split_id=ctx.split.split_id,
        horizon=ctx.horizon,
        sample_every=ctx.sample_every,
        window="IS",
    )
    if is_rec is None or is_rec.status != "ok":
        return ToolResult(
            ok=False,
            data=None,
            error=ToolErrorInfo(
                code=ToolErrorCode.NOT_FOUND,
                message=f"未找到对应 canonical_hash 的有效 IS 试验：{params.canonical_hash[:12]}",
                retryable=False,
            ),
            warnings=[],
            trial_id=None,
            meta=ToolMeta(tool="holdout.evaluate", counted_trial=False),
        )

    is_view = ctx.services.data_view_factory(ctx, None)
    # G3 规则 1–4 校验（审批、全局哈希唯一、IS 相关性 ≤ 0.95、run holdout_limit）
    check_holdout_evaluate_guards(
        ctx,
        approval_id=params.approval_id,
        canonical_hash=params.canonical_hash,
        expr=is_rec.expr,
        is_view=is_view,
    )

    if ctx.services.holdout_view_factory is None:
        raise RuntimeError("未配置 holdout_view_factory")

    res = ctx.ledger.reserve(ctx.run_id, 1, pool="post_gate", api_key_id=ctx.actor.api_key_id)
    try:
        ho_view = ctx.services.holdout_view_factory(ctx)
    except Exception:
        ctx.ledger.release(res)
        raise

    ic_s = factor_ic(is_rec.expr, ho_view.fields, ho_view.signal_dates, ho_view.forward_returns, ho_view.tradable_mask)
    st = ic_stats(ic_s)

    def _sf(v: float, default: float = 0.0) -> float:
        return float(v) if np.isfinite(v) else default

    n_periods_i = int(st.n)
    p_val = _sf(st.p, 1.0)
    icir_val = _sf(st.icir)
    metrics: dict[str, Any] = {
        "ic": _sf(st.ic),
        "icir": icir_val,
        "t": _sf(st.t),
        "p": p_val,
        "n_periods": n_periods_i,
    }

    run_kind = ctx.services.run_kind_lookup(ctx.run_id) if ctx.services.run_kind_lookup is not None else "research"
    cutoff = (
        None
        if run_kind == "interactive" or ctx.services.max_cutoff_lookup is None
        else ctx.services.max_cutoff_lookup(ctx.run_id)
    )
    contamination = _compute_contamination(cutoff, ctx.split.holdout_start, ctx.split.holdout_end)

    rec = TrialRecord(
        trial_id=0,
        run_id=ctx.run_id,
        tool="holdout.evaluate",
        window="HOLDOUT",
        canonical_hash=params.canonical_hash,
        expr=is_rec.expr,
        snapshot_id=ctx.snapshot_id,
        split_id=ctx.split.split_id,
        holdout_window_id=ctx.split.holdout_window_id,
        horizon=ctx.horizon,
        sample_every=ctx.sample_every,
        status="ok" if n_periods_i >= 3 else "error",
        idempotency_key=idem_key,
        created_at=ctx.clock.now_utc(),
        metrics=metrics,
        p_value=p_val,
        icir=icir_val,
        n_periods=n_periods_i,
        evidence_level="PSEUDO_OOS",
        contamination=contamination,
        extra={
            "approval_id": params.approval_id,
            "parent_trial_id": is_rec.trial_id,
            "actor": ctx.actor.id,
            "api_key_id": ctx.actor.api_key_id,
        },
    )
    tid = ctx.ledger.append(rec, res, idem_key)
    return ToolResult(
        ok=True,
        data={
            "trial_id": tid,
            "window": "HOLDOUT",
            "metrics": metrics,
            "evidence_level": "PSEUDO_OOS",
            "contamination": contamination,
        },
        error=None,
        warnings=[],
        trial_id=tid,
        meta=ToolMeta(tool="holdout.evaluate", counted_trial=True),
    )


# ---------- 2. registry.register ----------


class RegistryRegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=64)


class RegisteredFactorOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: int
    name: str
    status: Literal["approved"]


class RegistryRegisterOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factors: list[RegisteredFactorOut]


def _run_registry_register(ctx: ToolContext, params: RegistryRegisterIn) -> ToolResult:
    """工具自行核验审批状态为 approved 且 kind=register 后登记因子；绝不修改审批表。"""
    apv = ctx.services.approval_reader.get(params.approval_id)
    if apv is None or apv.gate != "register" or apv.run_id != ctx.run_id:
        return ToolResult(
            ok=False,
            data=None,
            error=ToolErrorInfo(
                code=ToolErrorCode.NOT_FOUND,
                message=f"未找到属于当前 run 的 register 审批：{params.approval_id}",
                retryable=False,
            ),
            warnings=[],
            trial_id=None,
            meta=ToolMeta(tool="registry.register", counted_trial=False),
        )
    if apv.status != "approved":
        raise ApprovalForbidden(
            f"审批 {params.approval_id} 当前状态为 {apv.status}，必须已批准后才能登记因子",
            details={"approval_id": params.approval_id, "status": apv.status},
        )

    proposed_items = apv.payload.get("candidates", [])
    try:
        approved = ctx.services.factor_repo.approve_for_register(
            approval_id=params.approval_id,
            selected_keys=apv.selected_candidate_keys,
            names=apv.names,
            proposed_items=proposed_items,
        )
    except ToolFailure as exc:
        return ToolResult(
            ok=False,
            data=None,
            error=ToolErrorInfo(code=exc.code, message=str(exc), retryable=exc.retryable),
            warnings=[],
            trial_id=None,
            meta=ToolMeta(tool="registry.register", counted_trial=False),
        )

    return ToolResult(
        ok=True,
        data={
            "factors": [{"factor_id": f.factor_id, "name": f.name, "status": "approved"} for f in approved],
        },
        error=None,
        warnings=[],
        trial_id=None,
        meta=ToolMeta(tool="registry.register", counted_trial=False),
    )


# ---------- 3. ops.propose ----------


class OpsProposalItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["retire_factor", "pause_strategy", "adjust_risk", "data_refresh", "other"]
    title: str = Field(min_length=2, max_length=120)
    reason: str = Field(min_length=4, max_length=500)
    fingerprint: str = Field(min_length=4, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)


class OpsProposeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposals: list[OpsProposalItem] = Field(min_length=1, max_length=5)


class OpsSkippedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    reason: str


class OpsProposeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_ids: list[str]
    skipped: list[OpsSkippedItem]


def _run_ops_propose(ctx: ToolContext, params: OpsProposeIn) -> ToolResult:
    approval_ids: list[str] = []
    skipped: list[dict[str, Any]] = []
    seen_fp: set[str] = set()

    for idx, prop in enumerate(params.proposals):
        if prop.fingerprint in seen_fp or ctx.services.approval_reader.has_fingerprint(prop.fingerprint):
            skipped.append({"index": idx, "reason": "duplicate_fingerprint"})
            continue
        seen_fp.add(prop.fingerprint)
        rnd = ctx.services.approval_reader.next_round(run_id=ctx.run_id, gate="ops")
        apv = ctx.services.approval_reader.ensure_pending(
            run_id=ctx.run_id,
            gate="ops",
            round=rnd,
            payload={
                "kind": prop.kind,
                "title": sanitize_text(prop.title, max_len=120),
                "reason": sanitize_text(prop.reason, max_len=500),
                "fingerprint": prop.fingerprint,
                "params": dict(prop.params),
            },
        )
        approval_ids.append(apv.approval_id)

    return ToolResult(
        ok=True,
        data={"approval_ids": approval_ids, "skipped": skipped},
        error=None,
        warnings=[],
        trial_id=None,
        meta=ToolMeta(tool="ops.propose", counted_trial=False),
    )


def build_internal_tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="holdout.evaluate",
            wire_name=canonical_to_wire("holdout.evaluate"),
            description="内部工具：在人工批准后对选中候选执行一次性 HOLDOUT 留出集评估。",
            profiles=frozenset({"internal"}),
            counts_trial=True,
            input_model=HoldoutEvaluateIn,
            output_model=HoldoutEvaluateOut,
            fn=_run_holdout_evaluate,
            timeout_s=30.0,
            annotations=ToolAnnotationsSpec(read_only_hint=False, idempotent_hint=True),
        ),
        ToolSpec(
            name="registry.register",
            wire_name=canonical_to_wire("registry.register"),
            description="内部工具：核验 register 审批已通过后将选中候选因子状态置为 approved。",
            profiles=frozenset({"internal"}),
            counts_trial=False,
            input_model=RegistryRegisterIn,
            output_model=RegistryRegisterOut,
            fn=_run_registry_register,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=False, idempotent_hint=True),
        ),
        ToolSpec(
            name="ops.propose",
            wire_name=canonical_to_wire("ops.propose"),
            description="内部工具：Monitor Graph 提交运维建议审批单（仅创建 pending 状态并按指纹去重）。",
            profiles=frozenset({"internal"}),
            counts_trial=False,
            input_model=OpsProposeIn,
            output_model=OpsProposeOut,
            fn=_run_ops_propose,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=False, idempotent_hint=False),
        ),
    ]

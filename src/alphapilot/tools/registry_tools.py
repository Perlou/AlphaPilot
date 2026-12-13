"""Research profile 因子库工具：registry.list 与 registry.propose（tools-and-mcp.md §3.1）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from alphapilot.tools.context import ToolContext
from alphapilot.tools.errors import ToolErrorCode, ToolFailure
from alphapilot.tools.guards import sanitize_text
from alphapilot.tools.models import (
    ToolAnnotationsSpec,
    ToolErrorInfo,
    ToolMeta,
    ToolResult,
    ToolSpec,
    canonical_to_wire,
)

DSL_NAME_PATTERN = r"^[a-z][a-z0-9_]{2,40}$"


class RegistryListIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegistryListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    expr: str


class RegistryListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[RegistryListItem]


def _run_registry_list(ctx: ToolContext, _params: RegistryListIn) -> ToolResult:
    """仅返回 production 因子与基线因子的 name 与 expr，不返回状态/来源 trial/holdout 指标。"""
    visible = ctx.services.factor_repo.list_research_visible()
    items = [{"name": fac.name, "expr": fac.expr} for fac in visible]
    return ToolResult(
        ok=True,
        data={"items": items},
        error=None,
        warnings=[],
        trial_id=None,
        meta=ToolMeta(tool="registry.list", counted_trial=False),
    )


class ProposeFactorItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: int
    name_suggestion: str = Field(pattern=DSL_NAME_PATTERN)
    rationale: str = Field(max_length=500)


class RegistryProposeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ProposeFactorItem] = Field(min_length=1, max_length=5)
    report_id: str | None = Field(default=None, max_length=64)


class ProposedFactorOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: int
    name: str
    status: Literal["candidate"]


class RegistryProposeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str
    status: Literal["pending"]
    factors: list[ProposedFactorOut]


def _run_registry_propose(ctx: ToolContext, params: RegistryProposeIn) -> ToolResult:
    run_kind = ctx.services.run_kind_lookup(ctx.run_id) if ctx.services.run_kind_lookup is not None else "research"
    if run_kind == "research":
        round_num = 0
    else:
        round_num = ctx.services.approval_reader.next_round(run_id=ctx.run_id, gate="register")

    # 校验每个 trial 必须是 IS 且状态为 ok
    validated_items: list[tuple[int, str, str, str, str]] = []
    for item in params.items:
        rec = ctx.ledger.get(item.trial_id)
        if rec is None or rec.window != "IS" or rec.status != "ok" or rec.tool != "factor.evaluate":
            return ToolResult(
                ok=False,
                data=None,
                error=ToolErrorInfo(
                    code=ToolErrorCode.NOT_FOUND,
                    message=f"目标 trial 必须是状态为 ok 的 IS 因子评估试验（trial_id={item.trial_id}）",
                    retryable=False,
                ),
                warnings=[],
                trial_id=None,
                meta=ToolMeta(tool="registry.propose", counted_trial=False),
            )
        clean_rationale = sanitize_text(item.rationale, max_len=500)
        validated_items.append((item.trial_id, item.name_suggestion, rec.expr, rec.canonical_hash, clean_rationale))

    # 对 research run 的 round=0 先检查是否已存在 pending 审批，避免重复插入 candidate 因子
    if run_kind == "research" and ctx.services.approval_reader.next_round(run_id=ctx.run_id, gate="register") > 0:
        # 已有 round=0 审批时直接复用
        existing_apv = ctx.services.approval_reader.ensure_pending(
            run_id=ctx.run_id,
            gate="register",
            round=0,
            payload={},
        )
        prev_factors = [
            {
                "factor_id": int(it["factor_id"]),
                "name": str(it["suggested_name"]),
                "status": "candidate",
            }
            for it in existing_apv.payload.get("candidates", [])
        ]
        return ToolResult(
            ok=True,
            data={"approval_id": existing_apv.approval_id, "status": "pending", "factors": prev_factors},
            error=None,
            warnings=[],
            trial_id=None,
            meta=ToolMeta(tool="registry.propose", counted_trial=False),
        )

    view = ctx.services.data_view_factory(ctx, None)
    try:
        created_factors = ctx.services.factor_repo.propose_candidates(run_id=ctx.run_id, items=validated_items)
    except ToolFailure as exc:
        return ToolResult(
            ok=False,
            data=None,
            error=ToolErrorInfo(code=exc.code, message=str(exc), retryable=exc.retryable),
            warnings=[],
            trial_id=None,
            meta=ToolMeta(tool="registry.propose", counted_trial=False),
        )

    candidates_payload: list[dict[str, Any]] = [
        {
            "factor_id": fac.factor_id,
            "trial_id": fac.trial_id,
            "candidate_key": fac.canonical_hash[:12],
            "canonical_hash": fac.canonical_hash,
            "suggested_name": fac.name,
            "expr": fac.expr,
            "rationale": fac.rationale,
            "approvable": True,
        }
        for fac in created_factors
    ]
    full_payload: dict[str, Any] = {
        "kind": "register",
        "report_id": params.report_id,
        "is_synthetic": view.is_synthetic,
        "candidates": candidates_payload,
    }
    if ctx.extra_approval_payload:
        for k, v in ctx.extra_approval_payload.items():
            full_payload.setdefault(k, v)
    approval = ctx.services.approval_reader.ensure_pending(
        run_id=ctx.run_id,
        gate="register",
        round=round_num,
        payload=full_payload,
    )
    return ToolResult(
        ok=True,
        data={
            "approval_id": approval.approval_id,
            "status": "pending",
            "factors": [
                {"factor_id": fac.factor_id, "name": fac.name, "status": "candidate"} for fac in created_factors
            ],
        },
        error=None,
        warnings=[],
        trial_id=None,
        meta=ToolMeta(tool="registry.propose", counted_trial=False),
    )


def build_registry_tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="registry.list",
            wire_name=canonical_to_wire("registry.list"),
            description="列出已上线的生产因子与基线因子的名称与表达式，供去重参考（不暴露状态与 holdout 信息）。",
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=RegistryListIn,
            output_model=RegistryListOut,
            fn=_run_registry_list,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True),
        ),
        ToolSpec(
            name="registry.propose",
            wire_name=canonical_to_wire("registry.propose"),
            description="将通过检验的 IS 因子提交入库审批（仅创建 pending 状态审批单，不能自动批准）。",
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=RegistryProposeIn,
            output_model=RegistryProposeOut,
            fn=_run_registry_propose,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=False, idempotent_hint=False),
        ),
    ]

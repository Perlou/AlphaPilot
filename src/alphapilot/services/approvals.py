"""应用服务层：内存版审批决策与过期服务（G4 / R10，仅此层允许修改审批状态）。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from alphapilot.core.errors import AlphaPilotError, DomainError, GuardrailError
from alphapilot.tools.context import Actor, ApprovalRecord, FactorRecord
from alphapilot.tools.memory_store import InMemoryStores

_DSL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
_APPROVER_ROLES = frozenset({"approver", "admin"})


@dataclass(frozen=True)
class FactorEventRecord:
    """因子生命周期审计事件（register_approved / register_rejected / register_expired）。"""

    event_id: int
    factor_id: int
    event: str
    actor: str
    approval_id: str
    created_at: datetime


class ApprovalServiceError(DomainError):
    """审批业务校验错误（对应 API 403/409/422）。"""

    def __init__(self, message: str, *, code: str = "E_APPROVAL_INVALID") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class InMemoryApprovalService:
    """M3 内存审批服务（M4 切换至 Postgres 事务版，接口与规则保持一致）。"""

    stores: InMemoryStores
    factor_events: list[FactorEventRecord] = field(default_factory=list)
    approval_items: dict[str, dict[str, bool]] = field(default_factory=dict)  # approval_id -> {cand_key: selected}

    def _emit_factor_event(self, *, factor_id: int, event: str, actor: str, approval_id: str) -> None:
        self.factor_events.append(
            FactorEventRecord(
                event_id=len(self.factor_events) + 1,
                factor_id=factor_id,
                event=event,
                actor=actor,
                approval_id=approval_id,
                created_at=self.stores.clock.now_utc(),
            )
        )

    def _reject_register_candidates(
        self,
        *,
        rec: ApprovalRecord,
        exclude_keys: set[str],
        event_name: str,
        actor: str,
    ) -> None:
        """将未选中或全部 register 候选置为终态 rejected，释放 live hash 并记录 factor_events。"""
        candidates = rec.payload.get("candidates", [])
        if not isinstance(candidates, list):
            return
        with self.stores.factors._lock:
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("candidate_key") or str(item.get("canonical_hash", ""))[:12])
                if key in exclude_keys:
                    continue
                fid = item.get("factor_id")
                if not isinstance(fid, int):
                    continue
                cur = self.stores.factors._records.get(fid)
                if cur is None or cur.status == "rejected":
                    continue
                self.stores.factors._records[fid] = FactorRecord(
                    factor_id=cur.factor_id,
                    name=cur.name,
                    expr=cur.expr,
                    canonical_hash=cur.canonical_hash,
                    kind=cur.kind,
                    status="rejected",
                    trial_id=cur.trial_id,
                    rationale=cur.rationale,
                    run_id=cur.run_id,
                )
                self._emit_factor_event(factor_id=fid, event=event_name, actor=actor, approval_id=rec.approval_id)

    def decide(  # noqa: PLR0912
        self,
        *,
        approval_id: str,
        actor: Actor,
        decision: Literal["approve", "reject"],
        reason: str,
        selected_candidate_keys: Sequence[str] = (),
        names: Mapping[str, str] | None = None,
        channel: str = "service",
    ) -> ApprovalRecord:
        """执行人工审批决策：强校验用户身份、approver 角色、理由必填与 hard_fail 禁止批准。"""
        if actor.kind != "user" or not (actor.roles & _APPROVER_ROLES):
            raise GuardrailError(
                "只有具备 approver/admin 角色的人类用户才能执行审批决策",
                code="E_APPROVAL_FORBIDDEN",
            )
        clean_reason = reason.strip()
        if not clean_reason:
            raise ApprovalServiceError("审批理由不能为空", code="E_REASON_REQUIRED")

        cur = self.stores.approvals.get(approval_id)
        if cur is None:
            raise ApprovalServiceError(f"未找到审批单：{approval_id}", code="E_NOT_FOUND")
        if cur.status != "pending":
            raise ApprovalServiceError(f"审批单 {approval_id} 已处于终态：{cur.status}", code="E_ALREADY_DECIDED")

        sel_keys = tuple(dict.fromkeys(selected_candidate_keys))
        candidates = cur.payload.get("candidates", [])
        approvable_keys: set[str] = set()
        all_keys: list[str] = []
        if isinstance(candidates, list):
            for c in candidates:
                if not isinstance(c, dict):
                    continue
                key = str(c.get("candidate_key") or str(c.get("canonical_hash", ""))[:12])
                all_keys.append(key)
                if c.get("approvable", True):
                    approvable_keys.add(key)

        if decision == "approve":
            if cur.gate in ("holdout", "register") and not sel_keys:
                raise ApprovalServiceError("批准 holdout/register 审批时必须至少选择一个候选", code="E_EMPTY_SELECTION")
            for k in sel_keys:
                if all_keys and k not in approvable_keys:
                    raise ApprovalServiceError(
                        f"候选 {k} 存在 hard_fail 或不在审批单中，禁止批准（诚实性原则五）",
                        code="E_HARD_FAIL_APPROVE",
                    )
            if cur.gate == "holdout":
                ho_lim = cur.payload.get("holdout_limit")
                if isinstance(ho_lim, int) and len(sel_keys) > ho_lim:
                    raise ApprovalServiceError(
                        f"所选候选数 {len(sel_keys)} 超过 holdout_limit={ho_lim}",
                        code="E_HOLDOUT_LIMIT",
                    )
            if cur.gate == "register" and names:
                for k, fname in names.items():
                    if not _DSL_NAME_RE.match(fname):
                        raise ApprovalServiceError(
                            f"因子名称不合法（{k} -> {fname}），必须匹配 ^[a-z][a-z0-9_]{{2,40}}$",
                            code="E_INVALID_NAME",
                        )

        new_status: Literal["approved", "rejected"] = "approved" if decision == "approve" else "rejected"
        final_selected = sel_keys if decision == "approve" else ()
        final_names = dict(names) if (decision == "approve" and names) else {}

        updated = ApprovalRecord(
            approval_id=cur.approval_id,
            run_id=cur.run_id,
            gate=cur.gate,
            round=cur.round,
            status=new_status,
            payload=cur.payload,
            selected_candidate_keys=final_selected,
            names=final_names,
            decided_by=actor.id,
            reason=clean_reason,
            created_at=cur.created_at,
        )
        with self.stores.approvals._lock:
            self.stores.approvals._by_id[approval_id] = updated

        # 记录 approval_items.selected 映射（spec v1.3 C5）
        sel_set = set(final_selected)
        self.approval_items[approval_id] = {k: (k in sel_set) for k in all_keys}

        # register 拒绝或部分批准：在 decide() 事务中将未选中候选置为 rejected（agents.md §5.4）
        if cur.gate == "register":
            self._reject_register_candidates(
                rec=updated,
                exclude_keys=sel_set if decision == "approve" else set(),
                event_name="register_rejected",
                actor=actor.id,
            )

        self.stores.audit.record(
            actor=actor.id,
            action="approval.decide",
            subject=approval_id,
            after={
                "gate": cur.gate,
                "decision": decision,
                "status": new_status,
                "selected_candidate_keys": list(final_selected),
                "reason": clean_reason,
                "channel": channel,
            },
        )
        return updated

    def expire(
        self,
        *,
        approval_id: str,
        ttl_hours: int = 168,
        actor_id: str = "system:expiry",
        reason: str | None = None,
    ) -> ApprovalRecord:
        """模拟 scheduler 过期扫描或 run 取消：将 pending 审批置为 expired，并释放 register 候选。"""
        cur = self.stores.approvals.get(approval_id)
        if cur is None:
            raise ApprovalServiceError(f"未找到审批单：{approval_id}", code="E_NOT_FOUND")
        if cur.status != "pending":
            raise AlphaPilotError(f"审批单 {approval_id} 已处于终态：{cur.status}")

        eff_reason = reason if reason is not None else f"审批超过 {ttl_hours} 小时未处理，系统自动过期"
        updated = ApprovalRecord(
            approval_id=cur.approval_id,
            run_id=cur.run_id,
            gate=cur.gate,
            round=cur.round,
            status="expired",
            payload=cur.payload,
            selected_candidate_keys=(),
            names={},
            decided_by=actor_id,
            reason=eff_reason,
            created_at=cur.created_at,
        )
        with self.stores.approvals._lock:
            self.stores.approvals._by_id[approval_id] = updated

        candidates = cur.payload.get("candidates", [])
        if isinstance(candidates, list):
            self.approval_items[approval_id] = {
                str(c.get("candidate_key") or str(c.get("canonical_hash", ""))[:12]): False
                for c in candidates
                if isinstance(c, dict)
            }

        if cur.gate == "register":
            self._reject_register_candidates(
                rec=updated,
                exclude_keys=set(),
                event_name="register_expired",
                actor=actor_id,
            )

        self.stores.audit.record(
            actor=actor_id,
            action="approval.expire",
            subject=approval_id,
            after={
                "gate": cur.gate,
                "status": "expired",
                "reason": eff_reason,
            },
        )
        return updated

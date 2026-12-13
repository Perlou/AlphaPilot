"""Postgres 事务版审批决策与过期服务（G4 / R10，仅此层允许修改审批状态；data-model.md §2.6）。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.db.audit import append_audit_async
from alphapilot.db.engine import pg_notify_async, set_tx_vars_async
from alphapilot.db.jobs import enqueue_job_async
from alphapilot.services.auth import Principal, has_role
from alphapilot.services.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PreconditionFailedError,
    PreconditionRequiredError,
    ValidationServiceError,
)
from alphapilot.services.pagination import decode_cursor, encode_cursor
from alphapilot.services.strategy_versions import create_strategy_version_from_production

_DSL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
_MIN_REASON_LEN = 10


def _format_approval_row(
    row: Any,
    *,
    items: list[dict[str, Any]] | None = None,
    viewer: Principal | None = None,
    allow_self: bool = True,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(row.id),
        "kind": str(row.kind),
        "status": str(row.status),
        "subject": {"type": str(row.subject_type), "id": str(row.subject_id)},
        "gate": str(row.gate) if row.gate is not None else None,
        "round": int(row.round),
        "action": str(row.action) if row.action is not None else None,
        "payload": dict(row.payload) if isinstance(row.payload, dict) else {},
        "decision": dict(row.decision) if isinstance(row.decision, dict) else None,
        "reason": str(row.reason) if row.reason is not None else None,
        "requested_by": str(row.requested_by),
        "requested_at": row.requested_at.isoformat(),
        "decided_by": str(row.decided_by) if row.decided_by is not None else None,
        "decided_at": row.decided_at.isoformat() if row.decided_at is not None else None,
        "self_approved": row.self_approved,
        "expires_at": row.expires_at.isoformat(),
        "version": int(row.version),
    }
    if items is not None:
        out["items"] = items
    if viewer is not None:
        is_self = viewer.user_id == str(row.requested_by)
        req_role: Literal["approver", "admin"] = (
            "admin" if str(row.action or "") == "release_kill_switch" else "approver"
        )
        role_ok = has_role(viewer.role, req_role)
        block_reasons: list[str] = []
        if str(row.status) != "pending":
            block_reasons.append("already_decided")
        if not role_ok:
            block_reasons.append(f"requires_{req_role}")
        if is_self and not allow_self:
            block_reasons.append("self_approval_forbidden")
        has_approvable = (not items) or any(not bool(it.get("hard_fail")) for it in items)
        if items and not has_approvable:
            block_reasons.append("all_candidates_hard_fail")
        can_decide = str(row.status) == "pending" and role_ok and (not is_self or allow_self)
        can_approve = can_decide and has_approvable
        out["viewer"] = {
            "can_decide": can_decide,
            "can_approve": can_approve,
            "is_self": is_self,
            "can_self_approve": allow_self,
            "block_reasons": block_reasons,
        }
    return out


async def _read_allow_self(session: AsyncSession) -> bool:
    row = (await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'approval.allow_self'"))).first()
    if row is not None and isinstance(row[0], bool):
        return bool(row[0])
    return True


async def _load_approval_items(session: AsyncSession, approval_id: str) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                """
                SELECT item_no, trial_id, factor_id, canonical_hash,
                       hard_fail, hard_fail_reasons, selected
                  FROM ap.approval_items
                 WHERE approval_id = :aid
                 ORDER BY item_no ASC
                """
            ),
            {"aid": approval_id},
        )
    ).all()
    return [
        {
            "item_no": int(r.item_no),
            "trial_id": int(r.trial_id) if r.trial_id is not None else None,
            "factor_id": int(r.factor_id) if r.factor_id is not None else None,
            "canonical_hash": str(r.canonical_hash).strip(),
            "candidate_key": str(r.canonical_hash).strip()[:12],
            "hard_fail": bool(r.hard_fail),
            "hard_fail_reasons": list(r.hard_fail_reasons or []),
            "selected": r.selected,
        }
        for r in rows
    ]


class PgApprovalService:
    """Postgres 版审批应用服务（唯一允许执行审批决策的服务层）。"""

    async def list_approvals(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
        viewer: Principal | None = None,
    ) -> dict[str, Any]:
        eff_limit = max(1, min(limit, 100))
        cursor_ts: datetime | None = None
        cursor_id: str | None = None
        if cursor:
            c = decode_cursor(cursor)
            if "t" in c and "id" in c:
                cursor_ts = datetime.fromisoformat(str(c["t"]))
                cursor_id = str(c["id"])

        rows = (
            await session.execute(
                text(
                    """
                    SELECT * FROM ap.approvals
                     WHERE (CAST(:status AS text) IS NULL OR status = CAST(:status AS ap.approval_status))
                       AND (CAST(:kind AS text) IS NULL OR kind = CAST(:kind AS ap.approval_kind))
                       AND (CAST(:cts AS timestamptz) IS NULL
                            OR (requested_at, id) < (CAST(:cts AS timestamptz), CAST(:cid AS text)))
                     ORDER BY requested_at DESC, id DESC
                     LIMIT :lim
                    """
                ),
                {
                    "status": status,
                    "kind": kind,
                    "cts": cursor_ts,
                    "cid": cursor_id,
                    "lim": eff_limit + 1,
                },
            )
        ).all()

        allow_self = await _read_allow_self(session)
        has_more = len(rows) > eff_limit
        page = rows[:eff_limit]
        next_cursor: str | None = None
        if has_more and page:
            last = page[-1]
            next_cursor = encode_cursor({"t": last.requested_at.isoformat(), "id": str(last.id)})

        return {
            "items": [_format_approval_row(r, viewer=viewer, allow_self=allow_self) for r in page],
            "next_cursor": next_cursor,
        }

    async def get_approval(
        self,
        session: AsyncSession,
        *,
        approval_id: str,
        viewer: Principal | None = None,
    ) -> dict[str, Any]:
        row = (await session.execute(text("SELECT * FROM ap.approvals WHERE id = :id"), {"id": approval_id})).first()
        if row is None:
            raise NotFoundError(f"未找到审批单：{approval_id}")
        items = await _load_approval_items(session, approval_id)
        allow_self = await _read_allow_self(session)
        return _format_approval_row(row, items=items, viewer=viewer, allow_self=allow_self)

    @staticmethod
    def _validate_selection(
        *,
        kind: str,
        decision: Literal["approve", "reject"],
        payload: dict[str, Any],
        items: list[dict[str, Any]],
        selected_keys: tuple[str, ...],
        names: Mapping[str, str],
    ) -> None:
        if decision != "approve":
            return
        if kind in ("holdout", "register") and not selected_keys:
            raise ValidationServiceError(
                "批准 holdout/register 审批时必须至少选择一个候选",
                error_type="empty-selection",
            )

        item_by_key = {it["candidate_key"]: it for it in items}
        for key in selected_keys:
            item = item_by_key.get(key)
            if item is None:
                raise ValidationServiceError(f"所选候选 {key} 不在该审批单中", error_type="invalid-candidate")
            if item["hard_fail"]:
                raise ConflictError(
                    f"候选 {key} 存在 hard_fail，禁止批准（诚实性原则五）",
                    error_type="hard-fail-approve",
                    extra={"candidate_key": key, "reasons": item["hard_fail_reasons"]},
                )

        if kind == "holdout":
            ho_lim = payload.get("holdout_limit")
            if isinstance(ho_lim, int) and len(selected_keys) > ho_lim:
                raise ValidationServiceError(
                    f"所选候选数 {len(selected_keys)} 超过 holdout_limit={ho_lim}",
                    error_type="holdout-limit",
                )

        if kind == "register":
            for k, fname in names.items():
                if not _DSL_NAME_RE.match(fname):
                    raise ValidationServiceError(
                        f"因子名称不合法（{k} -> {fname}），必须匹配 ^[a-z][a-z0-9_]{{2,40}}$",
                        error_type="invalid-factor-name",
                    )

    async def _apply_side_effects(
        self,
        session: AsyncSession,
        *,
        row: Any,
        approval_id: str,
        decision: Literal["approve", "reject"],
        clean_reason: str,
        actor: Principal,
        selected_keys: tuple[str, ...],
        names: dict[str, str],
        now: datetime,
    ) -> None:
        kind = str(row.kind)
        if kind == "register":
            # 未选中的或整体拒绝的候选因子在 decide() 事务中直接置为 rejected（释放 live hash）
            if decision == "reject":
                await session.execute(
                    text(
                        """
                        UPDATE ap.factors
                           SET status = 'rejected'
                         WHERE status = 'candidate'
                           AND id IN (SELECT factor_id FROM ap.approval_items WHERE approval_id = :aid)
                        """
                    ),
                    {"aid": approval_id},
                )
            else:
                await session.execute(
                    text(
                        """
                        UPDATE ap.factors
                           SET status = 'rejected'
                         WHERE status = 'candidate'
                           AND id IN (
                             SELECT factor_id FROM ap.approval_items
                              WHERE approval_id = :aid AND coalesce(selected, false) = false
                           )
                        """
                    ),
                    {"aid": approval_id},
                )

        if kind in ("holdout", "register") and row.subject_run_id is not None:
            rrow = (
                await session.execute(
                    text("SELECT kind::text AS kind FROM ap.research_runs WHERE id = :rid"),
                    {"rid": str(row.subject_run_id)},
                )
            ).first()
            if rrow is not None and str(rrow.kind) == "research":
                await enqueue_job_async(
                    session,
                    kind="research.resume",
                    payload={
                        "run_id": str(row.subject_run_id),
                        "approval_id": approval_id,
                        "gate": str(row.gate),
                        "decision": decision,
                        "selected": list(selected_keys),
                        "names": names,
                        "reason": clean_reason,
                        "decided_by": actor.user_id,
                    },
                    unique_key=f"research.resume:{approval_id}",
                )
        elif kind == "promote" and decision == "approve" and row.subject_factor_id is not None:
            frow = (
                await session.execute(
                    text("SELECT is_synthetic, status::text AS status FROM ap.factors WHERE id = :fid FOR UPDATE"),
                    {"fid": int(row.subject_factor_id)},
                )
            ).first()
            if frow is not None and bool(frow.is_synthetic):
                raise ConflictError("合成数据产生的因子禁止上线（诚实性原则六）", error_type="synthetic-data-forbidden")
            if frow is not None and str(frow.status) == "approved":
                await session.execute(
                    text(
                        """
                        UPDATE ap.factors
                           SET status = 'production', production_at = :now
                         WHERE id = :fid AND status = 'approved'
                        """
                    ),
                    {"now": now, "fid": int(row.subject_factor_id)},
                )
                await create_strategy_version_from_production(
                    session,
                    approval_id=approval_id,
                    actor=actor.user_id,
                )
        elif kind == "retire" and decision == "approve" and row.subject_factor_id is not None:
            frow = (
                await session.execute(
                    text("SELECT status::text AS status FROM ap.factors WHERE id = :fid FOR UPDATE"),
                    {"fid": int(row.subject_factor_id)},
                )
            ).first()
            was_prod = frow is not None and str(frow.status) == "production"
            await session.execute(
                text(
                    """
                    UPDATE ap.factors
                       SET status = 'retired', retired_at = :now
                     WHERE id = :fid AND status IN ('approved', 'production')
                    """
                ),
                {"now": now, "fid": int(row.subject_factor_id)},
            )
            if was_prod:
                await create_strategy_version_from_production(
                    session,
                    approval_id=approval_id,
                    actor=actor.user_id,
                )
        elif kind == "ops_action" and decision == "approve":
            await self._apply_ops_action(
                session,
                action=str(row.action or ""),
                payload=dict(row.payload) if isinstance(row.payload, dict) else {},
                approval_id=approval_id,
                actor=actor,
                reason=clean_reason,
                now=now,
            )

    async def _apply_ops_action(
        self,
        session: AsyncSession,
        *,
        action: str,
        payload: dict[str, Any],
        approval_id: str,
        actor: Principal,
        reason: str,
        now: datetime,
    ) -> None:
        """执行已批准的 ops_action 副作用（agents.md §8.4、api.md §2.3）。"""
        params = dict(payload.get("params") or payload)
        if action == "release_kill_switch":
            scope = str(params.get("scope") or "global")
            latest_nav = (
                await session.execute(text("SELECT reconciled FROM ap.nav_daily ORDER BY trade_date DESC LIMIT 1"))
            ).first()
            if latest_nav is not None and not bool(latest_nav.reconciled):
                raise ConflictError(
                    "最新一日模拟盘对账未通过，禁止解除 Kill-switch（spec §5.4）",
                    error_type="reconciliation-failed",
                )
            await session.execute(
                text(
                    """
                    UPDATE ap.kill_switch_state
                       SET engaged = false,
                           release_approval_id = :aid,
                           released_at = :now,
                           released_by = :actor,
                           version = version + 1
                     WHERE scope = :sc
                    """
                ),
                {"aid": approval_id, "now": now, "actor": actor.user_id, "sc": scope},
            )
            await session.execute(
                text(
                    """
                    UPDATE ap.paper_accounts
                       SET status = 'active', version = version + 1, updated_at = now()
                     WHERE status = 'paused'
                    """
                )
            )
            await pg_notify_async(session, "notifications", json.dumps({"t": "kill_switch.released", "scope": scope}))
        elif action == "pause_strategy":
            await session.execute(
                text("SELECT ap.engage_kill_switch('global', :reason, :actor)"),
                {"reason": f"审批执行 pause_strategy：{reason}", "actor": actor.user_id},
            )
            await session.execute(
                text(
                    """
                    UPDATE ap.paper_accounts
                       SET status = 'paused', version = version + 1, updated_at = now()
                     WHERE status = 'active'
                    """
                )
            )
        elif action == "retire_factor":
            fname = str(params.get("factor_name") or "")
            if not fname:
                return
            frow = (
                await session.execute(
                    text("SELECT id, status::text AS status FROM ap.factors WHERE name = :n FOR UPDATE"),
                    {"n": fname},
                )
            ).first()
            if frow is not None and str(frow.status) == "production":
                await session.execute(
                    text("UPDATE ap.factors SET status = 'retired', retired_at = :now WHERE id = :fid"),
                    {"now": now, "fid": int(frow.id)},
                )
                await create_strategy_version_from_production(
                    session,
                    approval_id=approval_id,
                    actor=actor.user_id,
                )
        elif action == "reduce_gross":
            target_gross = float(params.get("target_gross", 0.5))
            await session.execute(
                text(
                    """
                    INSERT INTO ap.app_settings (key, value, updated_by, updated_at)
                    VALUES ('trading.target_gross', CAST(:val AS jsonb), :actor, now())
                    ON CONFLICT (key) DO UPDATE
                      SET value = EXCLUDED.value,
                          updated_by = EXCLUDED.updated_by,
                          updated_at = now(),
                          version = ap.app_settings.version + 1
                    """
                ),
                {"val": json.dumps(target_gross), "actor": actor.user_id},
            )
        elif action == "rerun_data_update":
            td = str(params.get("date") or now.date().isoformat())
            await enqueue_job_async(
                session,
                kind="data.update",
                payload={"date": td, "source": str(params.get("source") or "auto"), "approval_id": approval_id},
                unique_key=f"data.update:{td}:ops:{approval_id}",
            )
        elif action == "rerun_pipeline":
            td = str(params.get("date") or now.date().isoformat())
            await enqueue_job_async(
                session,
                kind="pipeline.daily",
                payload={"date": td, "mode": "forward", "approval_id": approval_id},
                unique_key=f"pipeline.daily:{td}:ops:{approval_id}",
            )
        elif action == "no_action":
            return

    async def decide(
        self,
        session: AsyncSession,
        *,
        approval_id: str,
        actor: Principal,
        decision: Literal["approve", "reject"],
        reason: str,
        selected_candidate_keys: Sequence[str] = (),
        names: Mapping[str, str] | None = None,
        if_match_version: int | None = None,
        require_if_match: bool = True,
        request_id: str | None = None,
        channel: str = "api",
    ) -> dict[str, Any]:
        """执行人工审批决策（单事务：校验 → approval_items → approvals → 候选状态 → audit → resume job）。"""
        if require_if_match and if_match_version is None:
            raise PreconditionRequiredError("审批决策必须提供 If-Match 版本号")

        clean_reason = reason.strip()
        if len(clean_reason) < _MIN_REASON_LEN:
            raise ValidationServiceError(
                f"审批理由至少需要 {_MIN_REASON_LEN} 个字符",
                error_type="reason-too-short",
            )

        row = (
            await session.execute(
                text("SELECT * FROM ap.approvals WHERE id = :id FOR UPDATE"),
                {"id": approval_id},
            )
        ).first()
        if row is None:
            raise NotFoundError(f"未找到审批单：{approval_id}")

        req_role: Literal["approver", "admin"] = (
            "admin" if str(row.action or "") == "release_kill_switch" else "approver"
        )
        if not has_role(actor.role, req_role):
            raise ForbiddenError(f"执行该审批需要 {req_role} 及以上角色")

        if str(row.status) != "pending":
            raise ConflictError(f"审批单 {approval_id} 已处于终态：{row.status}", error_type="already-decided")

        if if_match_version is not None and int(row.version) != if_match_version:
            raise PreconditionFailedError(f"审批单版本不匹配：期望 {if_match_version}，当前 {int(row.version)}")

        allow_self = await _read_allow_self(session)
        is_self = actor.user_id == str(row.requested_by)
        if is_self and not allow_self:
            raise ForbiddenError("系统当前禁止审批自己发起的请求（approval.allow_self=false）")

        items = await _load_approval_items(session, approval_id)
        sel_keys = tuple(dict.fromkeys(str(k) for k in selected_candidate_keys))
        names_dict = {str(k): str(v) for k, v in (names or {}).items()}
        payload_dict = dict(row.payload) if isinstance(row.payload, dict) else {}

        self._validate_selection(
            kind=str(row.kind),
            decision=decision,
            payload=payload_dict,
            items=items,
            selected_keys=sel_keys,
            names=names_dict,
        )

        # 写入会话变量（factors_transition 触发器依赖）
        await set_tx_vars_async(
            session,
            actor=actor.user_id,
            approval_id=approval_id,
            reason=clean_reason,
            request_id=request_id,
        )

        # 1. 更新 approval_items.selected（必须在父审批离开 pending 之前）
        final_selected = sel_keys if decision == "approve" else ()
        final_names = names_dict if decision == "approve" else {}
        if items:
            if decision == "reject":
                await session.execute(
                    text("UPDATE ap.approval_items SET selected = false WHERE approval_id = :aid"),
                    {"aid": approval_id},
                )
            else:
                await session.execute(
                    text(
                        """
                        UPDATE ap.approval_items
                           SET selected = (left(canonical_hash, 12) = ANY(:keys))
                         WHERE approval_id = :aid
                        """
                    ),
                    {"keys": list(final_selected), "aid": approval_id},
                )

        # 2. 更新 approvals 状态与决策载荷
        new_status: Literal["approved", "rejected"] = "approved" if decision == "approve" else "rejected"
        decision_json = {
            "decision": decision,
            "selected_candidate_keys": list(final_selected),
            "names": final_names,
        }
        now = datetime.now(UTC)
        updated = (
            await session.execute(
                text(
                    """
                    UPDATE ap.approvals
                       SET status = CAST(:st AS ap.approval_status),
                           decision = CAST(:dec AS jsonb),
                           reason = :reason,
                           decided_by = :actor,
                           decided_at = :now,
                           self_approved = :self_apv
                     WHERE id = :aid AND version = :ver
                    RETURNING *
                    """
                ),
                {
                    "st": new_status,
                    "dec": json.dumps(decision_json, ensure_ascii=False),
                    "reason": clean_reason,
                    "actor": actor.user_id,
                    "now": now,
                    "self_apv": is_self,
                    "aid": approval_id,
                    "ver": int(row.version),
                },
            )
        ).first()
        if updated is None:
            raise PreconditionFailedError("审批单已被并发修改")

        # 3. 执行领域副作用（register 拒绝未选中候选 / 投递 research.resume / promote / retire）
        await self._apply_side_effects(
            session,
            row=row,
            approval_id=approval_id,
            decision=decision,
            clean_reason=clean_reason,
            actor=actor,
            selected_keys=final_selected,
            names=final_names,
            now=now,
        )

        # 4. 审计与通知
        await append_audit_async(
            session,
            actor=actor.user_id,
            action="approval.decide",
            subject=f"approval:{approval_id}",
            before={"status": "pending", "version": int(row.version)},
            after={
                "kind": str(row.kind),
                "status": new_status,
                "decision": decision,
                "selected_candidate_keys": list(final_selected),
                "reason": clean_reason,
                "self_approved": is_self,
                "channel": channel,
            },
            request_id=request_id,
        )
        await pg_notify_async(
            session,
            "notifications",
            json.dumps({"t": f"approval.{new_status}", "id": approval_id, "kind": str(row.kind)}),
        )
        refreshed_items = await _load_approval_items(session, approval_id)
        return _format_approval_row(updated, items=refreshed_items, viewer=actor, allow_self=allow_self)

    async def expire(
        self,
        session: AsyncSession,
        *,
        approval_id: str,
        now: datetime | None = None,
    ) -> bool:
        """通过数据库受控函数 ap.expire_approval 过期单个超期审批单（幂等）。"""
        val = (
            await session.execute(
                text("SELECT ap.expire_approval(:id, coalesce(CAST(:now AS timestamptz), now()))"),
                {"id": approval_id, "now": now},
            )
        ).scalar_one()
        return bool(val)

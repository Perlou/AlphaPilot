"""因子库、回测、LLM 用量与管理后台服务（api.md §2.4–§2.9）。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.ids import new_id
from alphapilot.db.audit import append_audit_async, verify_audit_chain_async
from alphapilot.db.jobs import retry_dead_job
from alphapilot.services.auth import Principal, RoleName
from alphapilot.services.errors import (
    ConflictError,
    NotFoundError,
    PreconditionFailedError,
    PreconditionRequiredError,
    ValidationServiceError,
)
from alphapilot.services.pagination import decode_cursor, encode_cursor


def _format_factor(row: Any) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "name": str(row.name),
        "kind": str(row.kind),
        "expr": str(row.expr) if row.expr is not None else None,
        "canonical_hash": str(row.canonical_hash).strip() if row.canonical_hash else None,
        "family": str(row.family) if row.family is not None else None,
        "description": str(row.description or ""),
        "status": str(row.status),
        "origin_run_id": str(row.origin_run_id) if row.origin_run_id else None,
        "origin_trial_id": int(row.origin_trial_id) if row.origin_trial_id is not None else None,
        "holdout_trial_id": int(row.holdout_trial_id) if row.holdout_trial_id is not None else None,
        "snapshot_id": str(row.snapshot_id) if row.snapshot_id else None,
        "is_synthetic": bool(row.is_synthetic),
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "production_at": row.production_at.isoformat() if row.production_at else None,
        "retired_at": row.retired_at.isoformat() if row.retired_at else None,
        "version": int(row.version),
        "created_by": str(row.created_by),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


class FactorsService:
    """因子库查询与 promote/retire 审批发起服务。"""

    async def list_factors(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        eff_limit = max(1, min(limit, 200))
        rows = (
            await session.execute(
                text(
                    """
                    SELECT * FROM ap.factors
                     WHERE (CAST(:st AS text) IS NULL OR status = CAST(:st AS ap.factor_status))
                       AND (CAST(:kd AS text) IS NULL OR kind = CAST(:kd AS ap.factor_kind))
                     ORDER BY id DESC
                     LIMIT :lim
                    """
                ),
                {"st": status, "kd": kind, "lim": eff_limit},
            )
        ).all()
        return {"items": [_format_factor(r) for r in rows], "next_cursor": None}

    async def get_factor(self, session: AsyncSession, *, factor_id: int) -> dict[str, Any]:
        row = (await session.execute(text("SELECT * FROM ap.factors WHERE id = :id"), {"id": factor_id})).first()
        if row is None:
            raise NotFoundError(f"未找到因子：{factor_id}")
        events = (
            await session.execute(
                text(
                    """
                    SELECT id, event, from_status::text AS from_status, to_status::text AS to_status,
                           approval_id, actor, reason, created_at
                      FROM ap.factor_events
                     WHERE factor_id = :fid
                     ORDER BY id ASC
                    """
                ),
                {"fid": factor_id},
            )
        ).all()
        out = _format_factor(row)
        out["events"] = [
            {
                "id": int(e.id),
                "event": str(e.event),
                "from_status": str(e.from_status) if e.from_status else None,
                "to_status": str(e.to_status),
                "approval_id": str(e.approval_id) if e.approval_id else None,
                "actor": str(e.actor),
                "reason": str(e.reason) if e.reason else None,
                "created_at": e.created_at.isoformat(),
            }
            for e in events
        ]
        return out

    async def _create_factor_approval(
        self,
        session: AsyncSession,
        *,
        factor_id: int,
        kind: str,
        principal: Principal,
        rationale: str,
        request_id: str | None,
    ) -> dict[str, Any]:
        row = (await session.execute(text("SELECT * FROM ap.factors WHERE id = :id"), {"id": factor_id})).first()
        if row is None:
            raise NotFoundError(f"未找到因子：{factor_id}")
        if kind == "promote":
            if bool(row.is_synthetic):
                raise ConflictError(
                    "合成数据快照产生的因子禁止上线（诚实性原则六）",
                    error_type="synthetic-data-forbidden",
                )
            if str(row.status) != "approved":
                raise ConflictError(f"只有 approved 状态因子可申请上线，当前状态：{row.status}")
        elif kind == "retire" and str(row.status) not in ("approved", "production"):
            raise ConflictError(f"只有 approved/production 状态因子可申请下线，当前状态：{row.status}")

        ttl_row = (
            await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'approval.ttl_hours'"))
        ).first()
        ttl_hours = int(ttl_row[0]) if (ttl_row is not None and isinstance(ttl_row[0], (int, float))) else 168
        now = datetime.now(UTC)
        apv_id = new_id("apv")
        payload = {
            "kind": kind,
            "factor_id": factor_id,
            "factor_name": str(row.name),
            "expr": str(row.expr or ""),
            "rationale": rationale.strip(),
        }
        try:
            inserted = (
                await session.execute(
                    text(
                        """
                        INSERT INTO ap.approvals (
                          id, kind, status, subject_type, subject_id,
                          subject_factor_id, payload, requested_by, requested_at, expires_at
                        ) VALUES (
                          :id, CAST(:kind AS ap.approval_kind), 'pending', 'factor', :sid,
                          :fid, CAST(:payload AS jsonb), :req_by, :now, :exp
                        )
                        RETURNING id, kind::text AS kind, status::text AS status, version, expires_at
                        """
                    ),
                    {
                        "id": apv_id,
                        "kind": kind,
                        "sid": str(factor_id),
                        "fid": factor_id,
                        "payload": json.dumps(payload, ensure_ascii=False),
                        "req_by": principal.user_id,
                        "now": now,
                        "exp": now + timedelta(hours=ttl_hours),
                    },
                )
            ).one()
        except IntegrityError as exc:
            raise ConflictError(f"因子 {factor_id} 已存在未完成的 {kind} 审批单") from exc

        await append_audit_async(
            session,
            actor=principal.user_id,
            action=f"factor.{kind}.request",
            subject=f"factor:{factor_id}",
            after={"approval_id": apv_id, "rationale": rationale.strip()},
            request_id=request_id,
        )
        return {
            "approval_id": str(inserted.id),
            "kind": str(inserted.kind),
            "status": str(inserted.status),
            "version": int(inserted.version),
            "expires_at": inserted.expires_at.isoformat(),
        }

    async def request_promote(
        self,
        session: AsyncSession,
        *,
        factor_id: int,
        principal: Principal,
        rationale: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._create_factor_approval(
            session,
            factor_id=factor_id,
            kind="promote",
            principal=principal,
            rationale=rationale,
            request_id=request_id,
        )

    async def request_retire(
        self,
        session: AsyncSession,
        *,
        factor_id: int,
        principal: Principal,
        rationale: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._create_factor_approval(
            session, factor_id=factor_id, kind="retire", principal=principal, rationale=rationale, request_id=request_id
        )


class BacktestsService:
    """回测结果查询服务。"""

    @staticmethod
    def _format(row: Any) -> dict[str, Any]:
        return {
            "id": str(row.id),
            "kind": str(row.kind),
            "run_id": str(row.run_id) if row.run_id else None,
            "trial_id": int(row.trial_id) if row.trial_id is not None else None,
            "window": str(row.window),
            "snapshot_id": str(row.snapshot_id),
            "config": dict(row.config) if isinstance(row.config, dict) else {},
            "metrics": dict(row.metrics) if isinstance(row.metrics, dict) else {},
            "nav_path": str(row.nav_path),
            "evidence_level": str(row.evidence_level),
            "is_synthetic": bool(row.is_synthetic),
            "created_by": str(row.created_by),
            "created_at": row.created_at.isoformat(),
        }

    async def list_backtests(
        self,
        session: AsyncSession,
        *,
        run_id: str | None = None,
        window: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        eff_limit = max(1, min(limit, 200))
        rows = (
            await session.execute(
                text(
                    """
                    SELECT * FROM ap.backtests
                     WHERE (CAST(:rid AS text) IS NULL OR run_id = :rid)
                       AND (CAST(:win AS text) IS NULL OR "window" = :win)
                     ORDER BY created_at DESC, id DESC
                     LIMIT :lim
                    """
                ),
                {"rid": run_id, "win": window, "lim": eff_limit},
            )
        ).all()
        return {"items": [self._format(r) for r in rows], "next_cursor": None}

    async def get_backtest(self, session: AsyncSession, *, backtest_id: str) -> dict[str, Any]:
        row = (await session.execute(text("SELECT * FROM ap.backtests WHERE id = :id"), {"id": backtest_id})).first()
        if row is None:
            raise NotFoundError(f"未找到回测记录：{backtest_id}")
        return self._format(row)


class LLMUsageService:
    """LLM 成本与 Token 用量统计服务。"""

    async def get_usage(
        self,
        session: AsyncSession,
        *,
        since: date | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        eff_since = since or (datetime.now(UTC).date() - timedelta(days=30))
        totals = (
            await session.execute(
                text(
                    """
                    SELECT count(*) AS n_calls,
                           coalesce(sum(CASE WHEN cache_hit THEN 1 ELSE 0 END), 0) AS n_cache_hits,
                           coalesce(sum(cost_usd), 0) AS total_usd,
                           coalesce(sum(input_tokens_cache_hit + input_tokens_cache_miss), 0) AS input_tokens,
                           coalesce(sum(output_tokens), 0) AS output_tokens,
                           coalesce(sum(reasoning_tokens), 0) AS reasoning_tokens
                      FROM ap.llm_calls
                     WHERE ts_start >= CAST(:since AS date)
                       AND (CAST(:rid AS text) IS NULL OR run_id = :rid)
                    """
                ),
                {"since": eff_since, "rid": run_id},
            )
        ).one()

        by_model = (
            await session.execute(
                text(
                    """
                    SELECT provider, model, count(*) AS calls, coalesce(sum(cost_usd), 0) AS cost_usd
                      FROM ap.llm_calls
                     WHERE ts_start >= CAST(:since AS date)
                       AND (CAST(:rid AS text) IS NULL OR run_id = :rid)
                     GROUP BY provider, model
                     ORDER BY cost_usd DESC
                    """
                ),
                {"since": eff_since, "rid": run_id},
            )
        ).all()

        by_day = (
            await session.execute(
                text(
                    """
                    SELECT (ts_start AT TIME ZONE 'Asia/Shanghai')::date AS day,
                           provider,
                           count(*) AS calls,
                           coalesce(sum(cost_usd), 0) AS cost_usd
                      FROM ap.llm_calls
                     WHERE ts_start >= CAST(:since AS date)
                       AND (CAST(:rid AS text) IS NULL OR run_id = :rid)
                     GROUP BY day, provider
                     ORDER BY day ASC, provider ASC
                    """
                ),
                {"since": eff_since, "rid": run_id},
            )
        ).all()

        cap_row = (
            await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'llm.daily_usd_cap'"))
        ).first()
        daily_cap = float(cap_row[0]) if (cap_row is not None and isinstance(cap_row[0], (int, float))) else 50.0

        return {
            "since": eff_since.isoformat(),
            "run_id": run_id,
            "daily_usd_cap": daily_cap,
            "totals": {
                "calls": int(totals.n_calls),
                "cache_hits": int(totals.n_cache_hits),
                "cost_usd": round(float(totals.total_usd), 6),
                "input_tokens": int(totals.input_tokens),
                "output_tokens": int(totals.output_tokens),
                "reasoning_tokens": int(totals.reasoning_tokens),
            },
            "by_model": [
                {
                    "provider": str(r.provider),
                    "model": str(r.model),
                    "calls": int(r.calls),
                    "cost_usd": round(float(r.cost_usd), 6),
                }
                for r in by_model
            ],
            "by_day": [
                {
                    "day": r.day.isoformat(),
                    "provider": str(r.provider),
                    "calls": int(r.calls),
                    "cost_usd": round(float(r.cost_usd), 6),
                }
                for r in by_day
            ],
        }


class AdminService:
    """管理员后台服务：用户管理、任务队列重试、系统设置与审计链校验。"""

    async def list_users(self, session: AsyncSession) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, username::text AS username, display_name, role::text AS role,
                           is_active, created_at, last_login_at
                      FROM ap.users
                     ORDER BY created_at DESC
                    """
                )
            )
        ).all()
        return [
            {
                "id": str(r.id),
                "username": str(r.username),
                "display_name": str(r.display_name),
                "role": str(r.role),
                "is_active": bool(r.is_active),
                "created_at": r.created_at.isoformat(),
                "last_login_at": r.last_login_at.isoformat() if r.last_login_at else None,
            }
            for r in rows
        ]

    async def update_user(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        role: RoleName | None = None,
        is_active: bool | None = None,
        display_name: str | None = None,
        actor: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        cur = (
            await session.execute(
                text("SELECT id, role::text AS role, is_active, token_version FROM ap.users WHERE id = :id"),
                {"id": user_id},
            )
        ).first()
        if cur is None:
            raise NotFoundError(f"未找到用户：{user_id}")

        bump_ver = (is_active is False) or (role is not None and role != str(cur.role))
        updated = (
            await session.execute(
                text(
                    """
                    UPDATE ap.users
                       SET role = coalesce(CAST(:role AS ap.user_role), role),
                           is_active = coalesce(:active, is_active),
                           display_name = coalesce(:dn, display_name),
                           token_version = token_version + CASE WHEN :bump THEN 1 ELSE 0 END,
                           updated_at = now()
                     WHERE id = :id
                    RETURNING id, username::text AS username, display_name, role::text AS role,
                              is_active, token_version, created_at
                    """
                ),
                {"role": role, "active": is_active, "dn": display_name, "bump": bump_ver, "id": user_id},
            )
        ).one()
        await append_audit_async(
            session,
            actor=actor,
            action="user.update",
            subject=f"user:{user_id}",
            before={"role": str(cur.role), "is_active": bool(cur.is_active)},
            after={"role": str(updated.role), "is_active": bool(updated.is_active)},
            request_id=request_id,
        )
        return {
            "id": str(updated.id),
            "username": str(updated.username),
            "display_name": str(updated.display_name),
            "role": str(updated.role),
            "is_active": bool(updated.is_active),
            "created_at": updated.created_at.isoformat(),
        }

    async def list_jobs(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        eff_limit = max(1, min(limit, 100))
        cursor_id: int | None = None
        if cursor:
            c = decode_cursor(cursor)
            if "id" in c:
                cursor_id = int(c["id"])

        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, kind, status::text AS status, priority, attempts, max_attempts,
                           unique_key, locked_by, last_error, created_at, finished_at
                      FROM ap.jobs
                     WHERE (CAST(:st AS text) IS NULL OR status = CAST(:st AS ap.job_status))
                       AND (CAST(:kd AS text) IS NULL OR kind = :kd)
                       AND (CAST(:cid AS bigint) IS NULL OR id < :cid)
                     ORDER BY id DESC
                     LIMIT :lim
                    """
                ),
                {"st": status, "kd": kind, "cid": cursor_id, "lim": eff_limit + 1},
            )
        ).all()
        has_more = len(rows) > eff_limit
        page = rows[:eff_limit]
        next_cursor = encode_cursor({"id": int(page[-1].id)}) if (has_more and page) else None
        return {
            "items": [
                {
                    "id": int(r.id),
                    "kind": str(r.kind),
                    "status": str(r.status),
                    "priority": int(r.priority),
                    "attempts": int(r.attempts),
                    "max_attempts": int(r.max_attempts),
                    "unique_key": str(r.unique_key),
                    "locked_by": str(r.locked_by) if r.locked_by else None,
                    "last_error": dict(r.last_error) if isinstance(r.last_error, dict) else None,
                    "created_at": r.created_at.isoformat(),
                    "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                }
                for r in page
            ],
            "next_cursor": next_cursor,
        }

    async def retry_job(
        self,
        session: AsyncSession,
        *,
        job_id: int,
        actor: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        ok = await retry_dead_job(session, job_id=job_id)
        if not ok:
            raise ConflictError(f"任务 {job_id} 不存在或不是 dead 状态")
        await append_audit_async(
            session,
            actor=actor,
            action="job.retry",
            subject=f"job:{job_id}",
            after={"status": "queued"},
            request_id=request_id,
        )
        return {"id": job_id, "status": "queued"}

    async def get_settings(self, session: AsyncSession) -> dict[str, Any]:
        rows = (
            await session.execute(
                text("SELECT key, value, version, updated_by, updated_at FROM ap.app_settings ORDER BY key")
            )
        ).all()
        return {
            "items": [
                {
                    "key": str(r.key),
                    "value": r.value,
                    "version": int(r.version),
                    "updated_by": str(r.updated_by) if r.updated_by else None,
                    "updated_at": r.updated_at.isoformat(),
                }
                for r in rows
            ]
        }

    async def update_setting(
        self,
        session: AsyncSession,
        *,
        key: str,
        value: Any,
        if_match_version: int | None,
        actor: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if if_match_version is None:
            raise PreconditionRequiredError("更新系统设置必须提供 If-Match 版本号")
        if key not in {"approval.allow_self", "approval.ttl_hours", "guards.daily_trial_cap", "llm.daily_usd_cap"}:
            raise ValidationServiceError(f"不允许通过 API 修改的配置键：{key}")
        cur = (
            await session.execute(
                text("SELECT value, version FROM ap.app_settings WHERE key = :k FOR UPDATE"),
                {"k": key},
            )
        ).first()
        if cur is None:
            raise NotFoundError(f"未找到配置项：{key}")
        if int(cur.version) != if_match_version:
            raise PreconditionFailedError(f"配置版本冲突：期望 {if_match_version}，当前 {int(cur.version)}")
        updated = (
            await session.execute(
                text(
                    """
                    UPDATE ap.app_settings
                       SET value = CAST(:v AS jsonb),
                           version = version + 1,
                           updated_by = :actor,
                           updated_at = now()
                     WHERE key = :k AND version = :ver
                    RETURNING key, value, version, updated_by, updated_at
                    """
                ),
                {"v": json.dumps(value), "actor": actor, "k": key, "ver": if_match_version},
            )
        ).one()
        await append_audit_async(
            session,
            actor=actor,
            action="settings.update",
            subject=f"setting:{key}",
            before={"value": cur.value, "version": int(cur.version)},
            after={"value": updated.value, "version": int(updated.version)},
            request_id=request_id,
        )
        return {
            "key": str(updated.key),
            "value": updated.value,
            "version": int(updated.version),
            "updated_by": str(updated.updated_by),
            "updated_at": updated.updated_at.isoformat(),
        }

    async def verify_audit(self, session: AsyncSession) -> dict[str, Any]:
        res = await verify_audit_chain_async(session)
        return {
            "ok": res.ok,
            "checked_rows": res.checked_rows,
            "head_seq": res.head_seq,
            "head_hash": res.head_hash,
            "problems": [{"chain_seq": p.chain_seq, "problem": p.problem} for p in res.problems],
        }

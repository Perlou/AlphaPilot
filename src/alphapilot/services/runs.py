"""研究任务应用服务（create / get / list / trials 脱敏 / report / events / cancel；api.md §2.2）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.clock import CN_TZ
from alphapilot.core.ids import new_id
from alphapilot.db.audit import append_audit_async
from alphapilot.db.engine import set_tx_vars_async
from alphapilot.db.jobs import enqueue_job_async
from alphapilot.services.auth import Principal
from alphapilot.services.errors import ConflictError, NotFoundError, ValidationServiceError
from alphapilot.services.pagination import decode_cursor, encode_cursor


def _format_run_row(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": str(row.kind),
        "goal": str(row.goal),
        "status": str(row.status),
        "outcome": str(row.outcome) if row.outcome is not None else None,
        "thread_id": str(row.thread_id) if row.thread_id is not None else None,
        "snapshot_id": str(row.snapshot_id),
        "split_id": str(row.split_id),
        "cfg": dict(row.cfg) if isinstance(row.cfg, dict) else {},
        "budget": {
            "max_trials": int(row.max_trials),
            "trials_used": int(row.trials_used),
            "post_gate_trials_used": int(row.post_gate_trials_used),
            "post_gate_trials_max": int(row.post_gate_trials_max),
            "max_llm_usd": float(row.max_llm_usd),
            "llm_cost_usd": float(row.llm_cost_usd),
        },
        "created_by": str(row.created_by),
        "actor": str(row.actor),
        "cancel_requested": bool(row.cancel_requested),
        "version": int(row.version),
        "error": dict(row.error) if isinstance(row.error, dict) else None,
        "manifest": dict(row.manifest) if isinstance(row.manifest, dict) else None,
        "created_at": row.created_at.isoformat(),
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "updated_at": row.updated_at.isoformat(),
    }


def _today_cn_utc_bounds() -> tuple[datetime, datetime]:
    today_cn = datetime.now(CN_TZ).date()
    d0 = datetime.combine(today_cn, time.min, tzinfo=CN_TZ)
    return d0.astimezone(UTC), (d0 + timedelta(days=1)).astimezone(UTC)


class RunsService:
    """研究任务（research_runs）的查询、创建与单事务取消服务。"""

    def __init__(self, *, allowed_models: set[str] | None = None) -> None:
        self._allowed_models = allowed_models

    async def _resolve_snapshot_and_split(
        self,
        session: AsyncSession,
        *,
        snapshot_id: str | None,
        split_id: str | None,
    ) -> tuple[str, Any]:
        if snapshot_id is None:
            srow = (
                await session.execute(
                    text("SELECT id FROM ap.data_snapshots ORDER BY as_of DESC, created_at DESC LIMIT 1")
                )
            ).first()
            if srow is None:
                raise ConflictError("系统中尚无可用数据快照，请先导入数据", error_type="no-snapshot")
            eff_snapshot_id = str(srow[0])
        else:
            srow = (
                await session.execute(text("SELECT id FROM ap.data_snapshots WHERE id = :id"), {"id": snapshot_id})
            ).first()
            if srow is None:
                raise NotFoundError(f"未找到数据快照：{snapshot_id}")
            eff_snapshot_id = snapshot_id

        if split_id is None:
            sprow = (await session.execute(text("SELECT * FROM ap.splits ORDER BY created_at DESC LIMIT 1"))).first()
            if sprow is None:
                raise ConflictError("系统中尚无可用样本切分版本（splits）", error_type="no-split")
        else:
            sprow = (await session.execute(text("SELECT * FROM ap.splits WHERE id = :id"), {"id": split_id})).first()
            if sprow is None:
                raise NotFoundError(f"未找到样本切分版本：{split_id}")
        return eff_snapshot_id, sprow

    async def create_run(
        self,
        session: AsyncSession,
        *,
        principal: Principal,
        goal: str,
        snapshot_id: str | None = None,
        split_id: str | None = None,
        max_trials: int = 30,
        max_llm_usd: float = 5.0,
        horizon: int = 5,
        sample_every: int = 5,
        holdout_limit: int = 2,
        llm_overrides: dict[str, str] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        clean_goal = goal.strip()
        if not (4 <= len(clean_goal) <= 500):
            raise ValidationServiceError("研究目标长度必须在 4 到 500 个字符之间")
        if not (1 <= max_trials <= 200):
            raise ValidationServiceError("max_trials 必须在 1 到 200 之间")
        if max_llm_usd <= 0:
            raise ValidationServiceError("max_llm_usd 必须大于 0")

        overrides = dict(llm_overrides or {})
        if self._allowed_models is not None:
            for role_name, model_ref in overrides.items():
                if model_ref not in self._allowed_models:
                    raise ValidationServiceError(
                        f"不支持的模型覆写：{role_name}={model_ref}",
                        error_type="unknown-model",
                    )

        eff_snapshot_id, sprow = await self._resolve_snapshot_and_split(
            session, snapshot_id=snapshot_id, split_id=split_id
        )

        # 校验当日项目 LLM 预算未耗尽
        cap_row = (
            await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'llm.daily_usd_cap'"))
        ).first()
        daily_cap = float(cap_row[0]) if (cap_row is not None and isinstance(cap_row[0], (int, float))) else 50.0
        d0, d1 = _today_cn_utc_bounds()
        day_spent = float(
            (
                await session.execute(
                    text(
                        """
                        SELECT coalesce(sum(cost_usd), 0)
                          FROM ap.llm_calls
                         WHERE NOT cache_hit AND ts_start >= :d0 AND ts_start < :d1
                        """
                    ),
                    {"d0": d0, "d1": d1},
                )
            ).scalar_one()
        )
        if day_spent >= daily_cap:
            raise ConflictError(
                f"项目当日 LLM 预算已用尽（${day_spent:.2f} / ${daily_cap:.2f}）",
                error_type="llm-daily-cap-exceeded",
            )

        # 从 app_settings 复制 approval.ttl_hours 快照到 run.cfg（唯一来源）
        ttl_row = (
            await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'approval.ttl_hours'"))
        ).first()
        ttl_hours = int(ttl_row[0]) if (ttl_row is not None and isinstance(ttl_row[0], (int, float))) else 168

        run_id = new_id("run")
        cfg = {
            "kind": "research",
            "snapshot_id": eff_snapshot_id,
            "split_id": str(sprow.id),
            "splits": {
                "split_id": str(sprow.id),
                "is_start": sprow.is_start.isoformat(),
                "is_end": sprow.is_end.isoformat(),
                "embargo_days": int(sprow.embargo_days),
                "holdout_start": sprow.holdout_start.isoformat(),
                "holdout_end": sprow.holdout_end.isoformat(),
                "data_end": sprow.data_end.isoformat(),
                "holdout_window_id": str(sprow.holdout_window_id),
            },
            "horizon": horizon,
            "sample_every": sample_every,
            "holdout_limit": holdout_limit,
            "approval_ttl_hours": ttl_hours,
            "budget": {"max_trials": max_trials, "max_llm_usd": max_llm_usd},
            "llm_overrides": overrides,
        }

        row = (
            await session.execute(
                text(
                    """
                    INSERT INTO ap.research_runs (
                      id, kind, goal, status, thread_id, snapshot_id, cfg, split_id,
                      max_trials, post_gate_trials_max, max_llm_usd,
                      created_by, actor, api_key_id
                    ) VALUES (
                      :id, 'research', :goal, 'queued', :tid, :snap, CAST(:cfg AS jsonb), :split,
                      :mt, :pg_max, :mlu,
                      :cby, :actor, :kid
                    )
                    RETURNING *
                    """
                ),
                {
                    "id": run_id,
                    "goal": clean_goal,
                    "tid": run_id,
                    "snap": eff_snapshot_id,
                    "cfg": json.dumps(cfg, ensure_ascii=False),
                    "split": str(sprow.id),
                    "mt": max_trials,
                    "pg_max": max(4, holdout_limit * 3),
                    "mlu": Decimal(str(round(max_llm_usd, 6))),
                    "cby": principal.user_id,
                    "actor": principal.actor_str,
                    "kid": principal.api_key_id,
                },
            )
        ).one()

        await enqueue_job_async(
            session,
            kind="research.start",
            payload={"run_id": run_id},
            unique_key=f"research.start:{run_id}",
        )
        await append_audit_async(
            session,
            actor=principal.user_id,
            action="run.create",
            subject=f"run:{run_id}",
            after={
                "goal": clean_goal,
                "snapshot_id": eff_snapshot_id,
                "split_id": str(sprow.id),
                "max_trials": max_trials,
                "max_llm_usd": max_llm_usd,
            },
            request_id=request_id,
        )
        return _format_run_row(row)

    async def get_run(self, session: AsyncSession, *, run_id: str) -> dict[str, Any]:
        row = (await session.execute(text("SELECT * FROM ap.research_runs WHERE id = :id"), {"id": run_id})).first()
        if row is None:
            raise NotFoundError(f"未找到研究任务：{run_id}")
        return _format_run_row(row)

    async def list_runs(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        created_by: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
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
                    SELECT * FROM ap.research_runs
                     WHERE (CAST(:status AS text) IS NULL OR status = CAST(:status AS ap.run_status))
                       AND (CAST(:cby AS text) IS NULL OR created_by = :cby)
                       AND (CAST(:cts AS timestamptz) IS NULL
                            OR (created_at, id) < (CAST(:cts AS timestamptz), CAST(:cid AS text)))
                     ORDER BY created_at DESC, id DESC
                     LIMIT :lim
                    """
                ),
                {
                    "status": status,
                    "cby": created_by,
                    "cts": cursor_ts,
                    "cid": cursor_id,
                    "lim": eff_limit + 1,
                },
            )
        ).all()

        has_more = len(rows) > eff_limit
        page = rows[:eff_limit]
        next_cursor: str | None = None
        if has_more and page:
            last = page[-1]
            next_cursor = encode_cursor({"t": last.created_at.isoformat(), "id": str(last.id)})
        return {"items": [_format_run_row(r) for r in page], "next_cursor": next_cursor}

    async def list_run_trials(
        self,
        session: AsyncSession,
        *,
        run_id: str,
        principal: Principal,
        window: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """返回 run 下的试验列表及是否触发了 HOLDOUT 脱敏标记。"""
        exists = (await session.execute(text("SELECT 1 FROM ap.research_runs WHERE id = :id"), {"id": run_id})).first()
        if exists is None:
            raise NotFoundError(f"未找到研究任务：{run_id}")

        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, run_id, tool, "window"::text AS window, expr, canonical_hash,
                           snapshot_id, split_id, holdout_window_id, status::text AS status,
                           ic, icir, t_stat, p_value, n_periods, ic_h1, ic_h2, coverage,
                           lookahead_ok, max_corr, max_corr_with, turnover, sr,
                           evidence_level::text AS evidence_level, contamination, created_at
                      FROM ap.trials
                     WHERE run_id = :rid
                       AND (CAST(:win AS text) IS NULL OR "window" = CAST(:win AS ap.trial_window))
                     ORDER BY id ASC
                    """
                ),
                {"rid": run_id, "win": window},
            )
        ).all()

        items: list[dict[str, Any]] = []
        redacted = False
        for r in rows:
            if str(r.window) in ("HOLDOUT", "RESERVED") and not principal.can_read_holdout:
                redacted = True
                continue
            items.append(
                {
                    "id": int(r.id),
                    "run_id": str(r.run_id),
                    "tool": str(r.tool),
                    "window": str(r.window),
                    "expr": str(r.expr),
                    "canonical_hash": str(r.canonical_hash).strip() if r.canonical_hash else None,
                    "snapshot_id": str(r.snapshot_id),
                    "split_id": str(r.split_id),
                    "holdout_window_id": str(r.holdout_window_id) if r.holdout_window_id else None,
                    "status": str(r.status),
                    "ic": r.ic,
                    "icir": r.icir,
                    "t_stat": r.t_stat,
                    "p_value": r.p_value,
                    "n_periods": r.n_periods,
                    "ic_h1": r.ic_h1,
                    "ic_h2": r.ic_h2,
                    "coverage": r.coverage,
                    "lookahead_ok": r.lookahead_ok,
                    "max_corr": r.max_corr,
                    "max_corr_with": str(r.max_corr_with) if r.max_corr_with else None,
                    "turnover": r.turnover,
                    "sr": r.sr,
                    "evidence_level": str(r.evidence_level),
                    "contamination": str(r.contamination) if r.contamination else None,
                    "created_at": r.created_at.isoformat(),
                }
            )
        return items, redacted

    async def get_run_report(self, session: AsyncSession, *, run_id: str) -> dict[str, Any]:
        row = (
            await session.execute(
                text("SELECT * FROM ap.research_reports WHERE run_id = :rid"),
                {"rid": run_id},
            )
        ).first()
        if row is None:
            raise NotFoundError(f"研究任务 {run_id} 尚未生成报告")
        return {
            "run_id": str(row.run_id),
            "markdown_template": str(row.markdown_template),
            "markdown_rendered": str(row.markdown_rendered),
            "facts": dict(row.facts) if isinstance(row.facts, dict) else {},
            "faithfulness_passed": bool(row.faithfulness_passed),
            "faithfulness_issues": list(row.faithfulness_issues or []),
            "rewrites": int(row.rewrites),
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }

    async def list_run_events_after(
        self,
        session: AsyncSession,
        *,
        run_id: str,
        after_id: int,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, run_id, type::text AS type, node, step, ts, payload
                      FROM ap.agent_events
                     WHERE run_id = :rid AND id > :after_id
                     ORDER BY id ASC
                     LIMIT :lim
                    """
                ),
                {"rid": run_id, "after_id": after_id, "lim": limit},
            )
        ).all()
        return [
            {
                "id": int(r.id),
                "run_id": str(r.run_id),
                "type": str(r.type),
                "node": str(r.node) if r.node is not None else None,
                "step": int(r.step) if r.step is not None else None,
                "ts": r.ts.isoformat(),
                "payload": dict(r.payload) if isinstance(r.payload, dict) else {},
            }
            for r in rows
        ]

    async def _expire_pending_approvals_for_cancel(
        self,
        session: AsyncSession,
        *,
        run_id: str,
        now: datetime,
        request_id: str | None,
    ) -> int:
        """单事务将名下全部 pending 审批置为 expired（decided_by=system:cancel, reason=run_cancelled）。"""
        pending = (
            await session.execute(
                text(
                    """
                    SELECT id, kind::text AS kind
                      FROM ap.approvals
                     WHERE subject_run_id = :rid AND status = 'pending'
                     FOR UPDATE
                    """
                ),
                {"rid": run_id},
            )
        ).all()
        count = 0
        for apv in pending:
            apv_id = str(apv.id)
            await set_tx_vars_async(
                session,
                actor="system:cancel",
                approval_id=apv_id,
                reason="run_cancelled",
                request_id=request_id,
            )
            await session.execute(
                text(
                    """
                    UPDATE ap.approvals
                       SET status = 'expired',
                           decision = '{"decision":"expire"}'::jsonb,
                           reason = 'run_cancelled',
                           decided_by = 'system:cancel',
                           decided_at = :now
                     WHERE id = :aid AND status = 'pending'
                    """
                ),
                {"now": now, "aid": apv_id},
            )
            if str(apv.kind) == "register":
                await session.execute(
                    text(
                        """
                        UPDATE ap.factors
                           SET status = 'rejected'
                         WHERE status = 'candidate'
                           AND id IN (SELECT factor_id FROM ap.approval_items WHERE approval_id = :aid)
                        """
                    ),
                    {"aid": apv_id},
                )
            await append_audit_async(
                session,
                actor="system:cancel",
                action="approval.expire",
                subject=f"approval:{apv_id}",
                before={"status": "pending"},
                after={"status": "expired", "reason": "run_cancelled"},
                request_id=request_id,
            )
            count += 1
        return count

    async def cancel_run(
        self,
        session: AsyncSession,
        *,
        run_id: str,
        principal: Principal,
        reason: str = "用户取消研究任务",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """取消研究任务（data-model.md §2.6 & §3.1 单事务约束）。"""
        row = (
            await session.execute(
                text("SELECT * FROM ap.research_runs WHERE id = :id FOR UPDATE"),
                {"id": run_id},
            )
        ).first()
        if row is None:
            raise NotFoundError(f"未找到研究任务：{run_id}")

        cur_status = str(row.status)
        if cur_status in ("completed", "cancelled", "failed"):
            raise ConflictError(f"研究任务已处于终态：{cur_status}", error_type="run-terminal")

        now = datetime.now(UTC)
        expired_count = await self._expire_pending_approvals_for_cancel(
            session, run_id=run_id, now=now, request_id=request_id
        )

        # 取消尚未被领取的 queued jobs
        await session.execute(
            text(
                """
                UPDATE ap.jobs
                   SET status = 'cancelled', finished_at = :now
                 WHERE status = 'queued' AND payload->>'run_id' = :rid
                """
            ),
            {"now": now, "rid": run_id},
        )

        if cur_status == "running" and str(row.kind) == "research":
            # 正在运行的图由 worker 在下一个节点边界检测 cancel_requested 并收尾
            updated = (
                await session.execute(
                    text(
                        """
                        UPDATE ap.research_runs
                           SET cancel_requested = true, version = version + 1, updated_at = :now
                         WHERE id = :rid
                        RETURNING *
                        """
                    ),
                    {"now": now, "rid": run_id},
                )
            ).one()
        else:
            updated = (
                await session.execute(
                    text(
                        """
                        UPDATE ap.research_runs
                           SET status = 'cancelled',
                               cancel_requested = true,
                               finished_at = :now,
                               version = version + 1,
                               updated_at = :now
                         WHERE id = :rid
                        RETURNING *
                        """
                    ),
                    {"now": now, "rid": run_id},
                )
            ).one()

        await append_audit_async(
            session,
            actor=principal.user_id,
            action="run.cancel",
            subject=f"run:{run_id}",
            before={"status": cur_status},
            after={
                "status": str(updated.status),
                "cancel_requested": True,
                "expired_approvals": expired_count,
                "reason": reason,
            },
            request_id=request_id,
        )
        return _format_run_row(updated)

    async def finalize_cancelled_run(self, session: AsyncSession, *, run_id: str) -> None:
        """Worker 在节点边界捕获 RunCancelled 后将 run 置为 cancelled 并清理残余 pending 审批。"""
        now = datetime.now(UTC)
        await self._expire_pending_approvals_for_cancel(session, run_id=run_id, now=now, request_id=None)
        await session.execute(
            text(
                """
                UPDATE ap.research_runs
                   SET status = 'cancelled',
                       cancel_requested = true,
                       finished_at = coalesce(finished_at, :now),
                       version = version + 1,
                       updated_at = :now
                 WHERE id = :rid AND status NOT IN ('completed', 'cancelled', 'failed')
                """
            ),
            {"now": now, "rid": run_id},
        )

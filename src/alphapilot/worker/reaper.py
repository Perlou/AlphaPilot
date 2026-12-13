"""后台清理与审批过期回收器（Reaper，data-model.md §6 & §2.6）。

职责：
1. 回收心跳超时（默认 60s）的 `running` 任务（回队或转 `dead`）
2. 清理过期的 `trial_reservations`（并退回 explore 池计数）与 `llm_reservations`
3. 扫描 `status='pending' AND expires_at < now()` 的审批单，逐条在独立事务中调用 `PgApprovalService.expire()`
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alphapilot.db.jobs import reap_stale_jobs
from alphapilot.services.approvals_pg import PgApprovalService


@dataclass(frozen=True)
class ReapReport:
    """单次 Reaper 巡检摘要。"""

    reaped_jobs: list[tuple[int, str, str]]
    expired_trial_reservations: int
    expired_llm_reservations: int
    expired_approvals: list[str]


class ReaperService:
    """定时或单次执行的僵尸任务、预算预留与超时审批清理服务。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        lease_timeout_s: int = 60,
    ) -> None:
        self._sf = session_factory
        self._lease_timeout_s = lease_timeout_s
        self._approvals = PgApprovalService()

    async def reap_once(self, *, now: datetime | None = None) -> ReapReport:
        """执行一轮完整巡检（每个过期审批独立事务，避免单条失败拖累整批）。"""
        async with self._sf() as session:
            reaped = await reap_stale_jobs(session, lease_timeout_s=self._lease_timeout_s)
            # 清理过期 trial_reservations 并退回 explore 池计数
            del_trials = (
                await session.execute(
                    text(
                        """
                        DELETE FROM ap.trial_reservations
                         WHERE expires_at <= coalesce(CAST(:now AS timestamptz), now())
                        RETURNING run_id, n, pool
                        """
                    ),
                    {"now": now},
                )
            ).all()
            for r in del_trials:
                if str(r[2]) == "explore":
                    await session.execute(
                        text(
                            """
                            UPDATE ap.research_runs
                               SET trials_used = greatest(0, trials_used - :n), updated_at = now()
                             WHERE id = :rid
                            """
                        ),
                        {"n": int(r[1]), "rid": str(r[0])},
                    )

            del_llm = (
                await session.execute(
                    text(
                        """
                        DELETE FROM ap.llm_reservations
                         WHERE expires_at <= coalesce(CAST(:now AS timestamptz), now())
                        RETURNING id
                        """
                    ),
                    {"now": now},
                )
            ).all()

            due_ids = [
                str(r[0])
                for r in (
                    await session.execute(
                        text(
                            """
                            SELECT id FROM ap.approvals
                             WHERE status = 'pending'
                               AND expires_at < coalesce(CAST(:now AS timestamptz), now())
                             ORDER BY expires_at ASC
                             LIMIT 100
                            """
                        ),
                        {"now": now},
                    )
                ).all()
            ]
            await session.commit()

        expired_apvs: list[str] = []
        for aid in due_ids:
            async with self._sf() as session:
                if await self._approvals.expire(session, approval_id=aid, now=now):
                    expired_apvs.append(aid)
                await session.commit()

        return ReapReport(
            reaped_jobs=reaped,
            expired_trial_reservations=len(del_trials),
            expired_llm_reservations=len(del_llm),
            expired_approvals=expired_apvs,
        )

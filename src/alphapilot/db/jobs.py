"""Postgres 任务队列操作（FOR UPDATE SKIP LOCKED、心跳、指数退避重试、优雅归还、Reaper；data-model.md §6）。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class JobRecord:
    """领取到的任务快照。"""

    id: int
    kind: str
    payload: dict[str, Any]
    status: str
    priority: int
    attempts: int
    max_attempts: int
    unique_key: str
    locked_by: str | None
    run_after: datetime
    created_at: datetime


def _row_to_job(row: Any) -> JobRecord:
    return JobRecord(
        id=int(row.id),
        kind=str(row.kind),
        payload=dict(row.payload) if isinstance(row.payload, dict) else {},
        status=str(row.status),
        priority=int(row.priority),
        attempts=int(row.attempts),
        max_attempts=int(row.max_attempts),
        unique_key=str(row.unique_key),
        locked_by=str(row.locked_by) if row.locked_by is not None else None,
        run_after=row.run_after,
        created_at=row.created_at,
    )


async def enqueue_job_async(
    session: AsyncSession,
    *,
    kind: str,
    payload: Mapping[str, Any],
    unique_key: str,
    priority: int = 0,
    run_after: datetime | None = None,
    max_attempts: int = 4,
    notify: bool = True,
) -> int | None:
    """幂等投递任务；若 unique_key 已存在则返回 None。"""
    row = (
        await session.execute(
            text(
                """
                INSERT INTO ap.jobs (kind, payload, unique_key, priority, run_after, max_attempts)
                VALUES (:kind, CAST(:payload AS jsonb), :ukey, :prio, coalesce(:run_after, now()), :max_att)
                ON CONFLICT (unique_key) DO NOTHING
                RETURNING id
                """
            ),
            {
                "kind": kind,
                "payload": json.dumps(dict(payload), ensure_ascii=False, default=str),
                "ukey": unique_key,
                "prio": priority,
                "run_after": run_after,
                "max_att": max_attempts,
            },
        )
    ).first()
    if row is None:
        return None
    if notify:
        await session.execute(text("SELECT pg_notify('jobs_new', :k)"), {"k": kind})
    return int(row[0])


def enqueue_job_sync(
    session: Session,
    *,
    kind: str,
    payload: Mapping[str, Any],
    unique_key: str,
    priority: int = 0,
    run_after: datetime | None = None,
    max_attempts: int = 4,
    notify: bool = True,
) -> int | None:
    """同步版幂等投递任务。"""
    row = session.execute(
        text(
            """
            INSERT INTO ap.jobs (kind, payload, unique_key, priority, run_after, max_attempts)
            VALUES (:kind, CAST(:payload AS jsonb), :ukey, :prio, coalesce(:run_after, now()), :max_att)
            ON CONFLICT (unique_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "kind": kind,
            "payload": json.dumps(dict(payload), ensure_ascii=False, default=str),
            "ukey": unique_key,
            "prio": priority,
            "run_after": run_after,
            "max_att": max_attempts,
        },
    ).first()
    if row is None:
        return None
    if notify:
        session.execute(text("SELECT pg_notify('jobs_new', :k)"), {"k": kind})
    return int(row[0])


async def claim_next_job(
    session: AsyncSession,
    *,
    worker_id: str,
    kinds: Sequence[str],
) -> JobRecord | None:
    """原子领取下一个就绪任务（FOR UPDATE SKIP LOCKED）。"""
    if not kinds:
        return None
    row = (
        await session.execute(
            text(
                """
                WITH next AS (
                  SELECT id FROM ap.jobs
                   WHERE status = 'queued' AND run_after <= now() AND kind = ANY(:kinds)
                   ORDER BY priority DESC, run_after ASC, id ASC
                   FOR UPDATE SKIP LOCKED
                   LIMIT 1
                )
                UPDATE ap.jobs j
                   SET status = 'running',
                       attempts = j.attempts + 1,
                       locked_by = :wid,
                       locked_at = now(),
                       heartbeat_at = now()
                  FROM next
                 WHERE j.id = next.id
                RETURNING j.*
                """
            ),
            {"kinds": list(kinds), "wid": worker_id},
        )
    ).first()
    return _row_to_job(row) if row is not None else None


async def heartbeat_job(session: AsyncSession, *, job_id: int, worker_id: str) -> bool:
    """刷新任务心跳；返回 False 表示租约已丢失（已被 reaper 回收）。"""
    res = await session.execute(
        text(
            """
            UPDATE ap.jobs
               SET heartbeat_at = now()
             WHERE id = :jid AND locked_by = :wid AND status = 'running'
            RETURNING id
            """
        ),
        {"jid": job_id, "wid": worker_id},
    )
    return res.first() is not None


async def succeed_job(
    session: AsyncSession,
    *,
    job_id: int,
    worker_id: str,
    result: Mapping[str, Any] | None = None,
) -> bool:
    """标记任务成功完成。"""
    res = await session.execute(
        text(
            """
            UPDATE ap.jobs
               SET status = 'succeeded',
                   result = CAST(:res AS jsonb),
                   finished_at = now(),
                   locked_by = NULL,
                   locked_at = NULL
             WHERE id = :jid AND locked_by = :wid AND status = 'running'
            RETURNING id
            """
        ),
        {
            "jid": job_id,
            "wid": worker_id,
            "res": json.dumps(dict(result), ensure_ascii=False, default=str) if result is not None else None,
        },
    )
    return res.first() is not None


async def fail_job(
    session: AsyncSession,
    *,
    job_id: int,
    worker_id: str,
    error: Mapping[str, Any],
    retryable: bool,
) -> str | None:
    """处理任务失败：可重试且未达上限则指数退避回队，否则转入 dead。返回最新状态。"""
    row = (
        await session.execute(
            text(
                """
                UPDATE ap.jobs
                   SET status = CASE WHEN :retryable AND attempts < max_attempts
                                     THEN 'queued'::ap.job_status ELSE 'dead'::ap.job_status END,
                       run_after = CASE WHEN :retryable AND attempts < max_attempts
                                        THEN now() + least(interval '30 seconds' * power(2, greatest(attempts - 1, 0)),
                                                           interval '10 minutes')
                                                   * (1 + random() * 0.2)
                                        ELSE run_after END,
                       last_error = CAST(:err AS jsonb),
                       locked_by = NULL,
                       locked_at = NULL,
                       finished_at = CASE WHEN :retryable AND attempts < max_attempts THEN NULL ELSE now() END
                 WHERE id = :jid AND locked_by = :wid AND status = 'running'
                RETURNING status
                """
            ),
            {
                "retryable": retryable,
                "err": json.dumps(dict(error), ensure_ascii=False, default=str),
                "jid": job_id,
                "wid": worker_id,
            },
        )
    ).first()
    return str(row[0]) if row is not None else None


async def requeue_graceful(session: AsyncSession, *, job_id: int, worker_id: str) -> bool:
    """SIGTERM 优雅退出时归还正在运行的任务，回退 attempts 计数。"""
    res = await session.execute(
        text(
            """
            UPDATE ap.jobs
               SET status = 'queued',
                   attempts = greatest(0, attempts - 1),
                   run_after = now(),
                   locked_by = NULL,
                   locked_at = NULL
             WHERE id = :jid AND locked_by = :wid AND status = 'running'
            RETURNING id
            """
        ),
        {"jid": job_id, "wid": worker_id},
    )
    return res.first() is not None


async def reap_stale_jobs(session: AsyncSession, *, lease_timeout_s: int = 60) -> list[tuple[int, str, str]]:
    """回收心跳超时的僵尸任务（返回 [(id, kind, new_status), ...]）。"""
    rows = (
        await session.execute(
            text(
                """
                UPDATE ap.jobs
                   SET status = CASE WHEN attempts < max_attempts
                                     THEN 'queued'::ap.job_status ELSE 'dead'::ap.job_status END,
                       run_after = now() + interval '30 seconds',
                       last_error = jsonb_build_object(
                         'type', 'LeaseExpired',
                         'locked_by', locked_by,
                         'heartbeat_at', heartbeat_at
                       ),
                       locked_by = NULL,
                       locked_at = NULL,
                       finished_at = CASE WHEN attempts < max_attempts THEN NULL ELSE now() END
                 WHERE status = 'running'
                   AND heartbeat_at < now() - make_interval(secs => :timeout_s)
                RETURNING id, kind, status
                """
            ),
            {"timeout_s": lease_timeout_s},
        )
    ).all()
    return [(int(r[0]), str(r[1]), str(r[2])) for r in rows]


async def retry_dead_job(session: AsyncSession, *, job_id: int) -> bool:
    """管理员手工重试 dead 任务：清零 attempts 与 finished_at 并回队。"""
    res = await session.execute(
        text(
            """
            UPDATE ap.jobs
               SET status = 'queued',
                   attempts = 0,
                   run_after = now(),
                   locked_by = NULL,
                   locked_at = NULL,
                   finished_at = NULL
             WHERE id = :jid AND status = 'dead'
            RETURNING id
            """
        ),
        {"jid": job_id},
    )
    if res.first() is None:
        return False
    await session.execute(text("SELECT pg_notify('jobs_new', 'retry')"))
    return True

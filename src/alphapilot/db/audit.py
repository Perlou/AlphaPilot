"""审计日志写入与哈希链校验（data-model.md §5）。

提供两种校验：
1. `verify_audit_chain_sql`：数据库内基于窗口函数与 `ap.audit_payload` 的校验。
2. `verify_chain`：纯 Python 离线校验实现（与 Postgres `ap.audit_payload` 拼接规则完全一致），
   可用于备份恢复后或脱离数据库校验。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, sessionmaker

GENESIS_HASH: bytes = b"\x00" * 32


@dataclass(frozen=True)
class AuditRow:
    """审计链离线校验单行输入。"""

    chain_seq: int
    ts: datetime
    actor: str
    action: str
    subject: str
    before_text: str | None
    after_text: str | None
    prev_hash: bytes
    hash: bytes


@dataclass(frozen=True)
class AuditChainProblem:
    """单条审计链校验异常。"""

    chain_seq: int
    problem: str  # 'hash_mismatch' | 'gap' | 'broken_link'


@dataclass(frozen=True)
class AuditVerifyResult:
    """审计链完整校验报告。"""

    ok: bool
    checked_rows: int
    head_seq: int
    head_hash: str | None
    problems: list[AuditChainProblem]


def format_audit_ts(ts: datetime) -> str:
    """按 Postgres `to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')` 格式化。"""
    dt = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_audit_hash(
    *,
    chain_seq: int,
    ts: datetime,
    actor: str,
    action: str,
    subject: str,
    before_text: str | None,
    after_text: str | None,
    prev_hash: bytes,
) -> bytes:
    """与 Postgres `ap.audit_payload` + `sha256(prev_hash || payload)` 完全等价的哈希计算。"""
    payload_text = "\x1f".join(
        [
            str(chain_seq),
            format_audit_ts(ts),
            actor,
            action,
            subject,
            before_text if before_text is not None else "null",
            after_text if after_text is not None else "null",
        ]
    )
    return hashlib.sha256(prev_hash + payload_text.encode("utf-8")).digest()


def verify_chain(
    rows: Iterable[AuditRow],
    *,
    anchor_seq: int | None = None,
    anchor_hash: bytes | None = None,
) -> AuditVerifyResult:
    """独立 Python 实现的审计哈希链校验（供 `ap audit verify` 离线复核）。"""
    problems: list[AuditChainProblem] = []
    expected_prev: bytes = GENESIS_HASH
    prev_seq = 0
    checked = 0
    head_seq = 0
    head_hash_bytes: bytes | None = None

    for row in rows:
        checked += 1
        recomputed = compute_audit_hash(
            chain_seq=row.chain_seq,
            ts=row.ts,
            actor=row.actor,
            action=row.action,
            subject=row.subject,
            before_text=row.before_text,
            after_text=row.after_text,
            prev_hash=row.prev_hash,
        )
        if anchor_seq is not None and checked == 1 and row.chain_seq == anchor_seq:
            if row.hash != recomputed or (anchor_hash is not None and row.hash != anchor_hash):
                problems.append(AuditChainProblem(chain_seq=row.chain_seq, problem="hash_mismatch"))
        elif row.hash != recomputed:
            problems.append(AuditChainProblem(chain_seq=row.chain_seq, problem="hash_mismatch"))
        elif prev_seq + 1 != row.chain_seq:
            problems.append(AuditChainProblem(chain_seq=row.chain_seq, problem="gap"))
        elif row.prev_hash != expected_prev:
            problems.append(AuditChainProblem(chain_seq=row.chain_seq, problem="broken_link"))

        expected_prev = row.hash
        prev_seq = row.chain_seq
        head_seq = row.chain_seq
        head_hash_bytes = row.hash

    return AuditVerifyResult(
        ok=(len(problems) == 0),
        checked_rows=checked,
        head_seq=head_seq,
        head_hash=head_hash_bytes.hex() if head_hash_bytes is not None else None,
        problems=problems,
    )


_VERIFY_SQL = text(
    """
    WITH c AS (
      SELECT chain_seq, prev_hash, hash,
             lag(hash) OVER (ORDER BY chain_seq)      AS expected_prev,
             lag(chain_seq) OVER (ORDER BY chain_seq) AS prev_seq,
             public.digest(prev_hash || ap.audit_payload(a), 'sha256') AS recomputed
      FROM ap.audit_log a
    )
    SELECT chain_seq,
           CASE WHEN hash <> recomputed THEN 'hash_mismatch'
                WHEN coalesce(prev_seq, 0) + 1 <> chain_seq THEN 'gap'
                WHEN prev_hash <> coalesce(
                  expected_prev,
                  '\\x0000000000000000000000000000000000000000000000000000000000000000'::bytea
                ) THEN 'broken_link' END AS problem
    FROM c
    WHERE hash <> recomputed
       OR coalesce(prev_seq, 0) + 1 <> chain_seq
       OR prev_hash <> coalesce(
            expected_prev,
            '\\x0000000000000000000000000000000000000000000000000000000000000000'::bytea
          )
    ORDER BY chain_seq
    LIMIT 100
    """
)


def _dump_json(val: Mapping[str, Any] | None) -> str | None:
    if val is None:
        return None
    return json.dumps(dict(val), ensure_ascii=False, default=str)


def append_audit_sync(
    session: Session,
    *,
    actor: str,
    action: str,
    subject: str,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    request_id: str | None = None,
    trace_id: str | None = None,
) -> int:
    """在当前同步事务内追加审计日志（chain_seq/prev_hash/hash 由 audit_chain trigger 计算）。"""
    row = session.execute(
        text(
            """
            INSERT INTO ap.audit_log (actor, action, subject, before, after, request_id, trace_id)
            VALUES (:actor, :action, :subject, CAST(:before AS jsonb), CAST(:after AS jsonb), :request_id, :trace_id)
            RETURNING chain_seq
            """
        ),
        {
            "actor": actor,
            "action": action,
            "subject": subject,
            "before": _dump_json(before),
            "after": _dump_json(after),
            "request_id": request_id,
            "trace_id": trace_id,
        },
    ).one()
    return int(row[0])


async def append_audit_async(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    subject: str,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    request_id: str | None = None,
    trace_id: str | None = None,
) -> int:
    """在当前异步事务内追加审计日志。"""
    row = (
        await session.execute(
            text(
                """
                INSERT INTO ap.audit_log (actor, action, subject, before, after, request_id, trace_id)
                VALUES (
                    :actor, :action, :subject,
                    CAST(:before AS jsonb), CAST(:after AS jsonb),
                    :request_id, :trace_id
                )
                RETURNING chain_seq
                """
            ),
            {
                "actor": actor,
                "action": action,
                "subject": subject,
                "before": _dump_json(before),
                "after": _dump_json(after),
                "request_id": request_id,
                "trace_id": trace_id,
            },
        )
    ).one()
    return int(row[0])


def verify_audit_chain_sync(session: Session, *, python_cross_check: bool = True) -> AuditVerifyResult:
    """同步校验审计链（先跑 SQL 窗口函数，再可选用 Python 独立复算一次）。"""
    probs = [AuditChainProblem(chain_seq=int(r[0]), problem=str(r[1])) for r in session.execute(_VERIFY_SQL).all()]
    summary = session.execute(text("SELECT count(*), coalesce(max(chain_seq), 0) FROM ap.audit_log")).one()
    checked = int(summary[0])
    head_seq = int(summary[1])
    head_hash: str | None = None
    if head_seq > 0:
        hrow = session.execute(
            text("SELECT hash FROM ap.audit_log WHERE chain_seq = :seq"),
            {"seq": head_seq},
        ).first()
        if hrow is not None:
            head_hash = bytes(hrow[0]).hex()

    if not probs and python_cross_check and checked > 0:
        raw_rows = session.execute(
            text(
                """
                SELECT chain_seq, ts, actor, action, subject, before::text, after::text, prev_hash, hash
                FROM ap.audit_log
                ORDER BY chain_seq ASC
                """
            )
        ).all()
        audit_rows = [
            AuditRow(
                chain_seq=int(r[0]),
                ts=r[1],
                actor=str(r[2]),
                action=str(r[3]),
                subject=str(r[4]),
                before_text=str(r[5]) if r[5] is not None else None,
                after_text=str(r[6]) if r[6] is not None else None,
                prev_hash=bytes(r[7]),
                hash=bytes(r[8]),
            )
            for r in raw_rows
        ]
        py_res = verify_chain(audit_rows)
        if not py_res.ok:
            return py_res

    return AuditVerifyResult(
        ok=(len(probs) == 0),
        checked_rows=checked,
        head_seq=head_seq,
        head_hash=head_hash,
        problems=probs,
    )


async def verify_audit_chain_async(session: AsyncSession) -> AuditVerifyResult:
    """异步校验审计链（供 /api/v1/admin/audit/verify 调用）。"""
    probs = [
        AuditChainProblem(chain_seq=int(r[0]), problem=str(r[1])) for r in (await session.execute(_VERIFY_SQL)).all()
    ]
    summary = (await session.execute(text("SELECT count(*), coalesce(max(chain_seq), 0) FROM ap.audit_log"))).one()
    checked = int(summary[0])
    head_seq = int(summary[1])
    head_hash: str | None = None
    if head_seq > 0:
        hrow = (
            await session.execute(
                text("SELECT hash FROM ap.audit_log WHERE chain_seq = :seq"),
                {"seq": head_seq},
            )
        ).first()
        if hrow is not None:
            head_hash = bytes(hrow[0]).hex()
    return AuditVerifyResult(
        ok=(len(probs) == 0),
        checked_rows=checked,
        head_seq=head_seq,
        head_hash=head_hash,
        problems=probs,
    )


class PgAuditSink:
    """实现 tools.context.AuditSink 协议的 Postgres 审计写入器。"""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    def record(
        self,
        *,
        actor: str,
        action: str,
        subject: str,
        after: Mapping[str, Any],
    ) -> None:
        with self._sf() as session:
            append_audit_sync(session, actor=actor, action=action, subject=subject, after=after)
            session.commit()

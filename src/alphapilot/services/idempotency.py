"""HTTP 幂等键服务（Idempotency-Key，api.md §1.5）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.services.errors import ConflictError


@dataclass(frozen=True)
class IdempotencyHit:
    status_code: int
    body: dict[str, Any]


def hash_request_body(method: str, path: str, body: dict[str, Any]) -> bytes:
    canonical = json.dumps({"m": method.upper(), "p": path, "b": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).digest()


async def begin_idempotency(
    session: AsyncSession,
    *,
    principal_id: str,
    key: str,
    method: str,
    path: str,
    body: dict[str, Any],
) -> IdempotencyHit | None:
    """尝试登记幂等键；若已成功则返回缓存响应，若请求体不一致或仍在处理中则抛 409。"""
    req_hash = hash_request_body(method, path, body)
    inserted = (
        await session.execute(
            text(
                """
                INSERT INTO ap.idempotency_keys (principal_id, key, method, path, request_hash, status)
                VALUES (:pid, :k, :m, :p, :rh, 'in_progress')
                ON CONFLICT (principal_id, key) DO NOTHING
                RETURNING key
                """
            ),
            {"pid": principal_id, "k": key, "m": method.upper(), "p": path, "rh": req_hash},
        )
    ).first()
    if inserted is not None:
        return None

    existing = (
        await session.execute(
            text(
                """
                SELECT method, path, request_hash, status, response_status, response_body
                  FROM ap.idempotency_keys
                 WHERE principal_id = :pid AND key = :k
                """
            ),
            {"pid": principal_id, "k": key},
        )
    ).one()
    if bytes(existing.request_hash) != req_hash or str(existing.method) != method.upper() or str(existing.path) != path:
        raise ConflictError(
            "相同 Idempotency-Key 携带了不同的请求体或路径",
            error_type="idempotency-conflict",
        )
    if str(existing.status) != "done" or existing.response_status is None:
        raise ConflictError(
            "相同 Idempotency-Key 的请求正在处理中，请稍后重试",
            error_type="idempotency-in-progress",
        )
    return IdempotencyHit(
        status_code=int(existing.response_status),
        body=dict(existing.response_body) if isinstance(existing.response_body, dict) else {},
    )


async def finish_idempotency(
    session: AsyncSession,
    *,
    principal_id: str,
    key: str,
    status_code: int,
    body: dict[str, Any],
) -> None:
    await session.execute(
        text(
            """
            UPDATE ap.idempotency_keys
               SET status = 'done',
                   response_status = :sc,
                   response_body = CAST(:rb AS jsonb)
             WHERE principal_id = :pid AND key = :k
            """
        ),
        {
            "sc": status_code,
            "rb": json.dumps(body, ensure_ascii=False, default=str),
            "pid": principal_id,
            "k": key,
        },
    )

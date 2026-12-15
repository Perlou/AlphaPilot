"""MCP Streamable HTTP API Key 鉴权中间件（tools-and-mcp.md §5.3–§5.4）。"""

from __future__ import annotations

import hashlib
import hmac
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal, Protocol

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from alphapilot.tools.context import Actor
from alphapilot.tools.errors import ToolErrorCode

ALLOWED_MCP_ROLES: frozenset[str] = frozenset({"researcher", "approver", "admin"})
FORBIDDEN_MCP_SCOPES: frozenset[str] = frozenset({"holdout:read"})

# 当前 HTTP 请求对应的已鉴权 Actor（stdio 模式不经过此 middleware）
current_mcp_actor: ContextVar[Actor | None] = ContextVar("current_mcp_actor", default=None)


def hash_api_key(raw_key: str) -> str:
    """对明文 API key 计算 sha256 十六进制摘要（库中永不存明文）。"""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApiKeyRecord:
    """API Key 鉴权记录（只存 sha256 摘要）。"""

    key_id: str
    user_id: str
    key_sha256: str
    roles: frozenset[str]
    scopes: frozenset[str] = frozenset()
    active: bool = True


class ApiKeyRepository(Protocol):
    """API Key 查询接口（M2 内存实现，M4 Postgres 实现）。"""

    def verify(self, raw_key: str) -> ApiKeyRecord | None: ...


class InMemoryApiKeyRepository:
    """内存版 API Key 仓储（使用 hmac.compare_digest 常数时间比较）。"""

    def __init__(self, records: list[ApiKeyRecord] | None = None) -> None:
        self._records: list[ApiKeyRecord] = list(records) if records is not None else []

    def add(
        self,
        *,
        key_id: str,
        user_id: str,
        raw_key: str,
        roles: frozenset[str] = frozenset({"researcher"}),
        scopes: frozenset[str] = frozenset(),
        active: bool = True,
    ) -> ApiKeyRecord:
        rec = ApiKeyRecord(
            key_id=key_id,
            user_id=user_id,
            key_sha256=hash_api_key(raw_key),
            roles=roles,
            scopes=scopes,
            active=active,
        )
        self._records.append(rec)
        return rec

    def verify(self, raw_key: str) -> ApiKeyRecord | None:
        digest = hash_api_key(raw_key)
        matched: ApiKeyRecord | None = None
        for rec in self._records:
            if hmac.compare_digest(rec.key_sha256, digest):
                matched = rec
        if matched is None or not matched.active:
            return None
        return matched


def _extract_raw_key(request: Request) -> str | None:
    header_key = request.headers.get("x-api-key")
    if header_key:
        return header_key.strip()
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


class ApiKeyMiddleware(BaseHTTPMiddleware):
    """校验 X-API-Key / Authorization: Bearer；拒绝 holdout:read scope，不泄露失败原因。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        repo: ApiKeyRepository,
        profile: Literal["research", "ops"],
    ) -> None:
        super().__init__(app)
        self._repo = repo
        self._profile = profile

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # 仅放行只读容器存活探针 /healthz，其余所有路径均强制校验 API Key
        if request.method == "GET" and request.url.path == "/healthz":
            return await call_next(request)

        raw_key = _extract_raw_key(request)
        if not raw_key:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        rec = self._repo.verify(raw_key)
        if rec is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        # spec §5.7 / tools-and-mcp.md §5.4：MCP 强制拒绝带 holdout:read scope 的 API key
        if rec.scopes & FORBIDDEN_MCP_SCOPES:
            return JSONResponse(
                {"error": ToolErrorCode.PROFILE_FORBIDDEN, "message": "MCP 禁止使用含 holdout:read 权限的密钥"},
                status_code=403,
            )

        if not (rec.roles & ALLOWED_MCP_ROLES):
            return JSONResponse(
                {"error": ToolErrorCode.PROFILE_FORBIDDEN, "message": "角色权限不足"},
                status_code=403,
            )

        actor = Actor(
            kind="mcp-client",
            id=f"mcp-client:apikey:{rec.key_id}",
            roles=rec.roles,
            api_key_id=rec.key_id,
        )
        token = current_mcp_actor.set(actor)
        try:
            return await call_next(request)
        finally:
            current_mcp_actor.reset(token)

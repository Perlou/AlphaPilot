"""FastAPI 依赖注入容器、会话管理、主体验证与 RBAC 守卫（api.md §1.2）。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from alphapilot.core.settings import Settings
from alphapilot.db.event_hub import EventHub
from alphapilot.services.alt_query import AltQueryService
from alphapilot.services.approvals_pg import PgApprovalService
from alphapilot.services.auth import AuthService, Principal, RoleName, has_role
from alphapilot.services.catalog import AdminService, BacktestsService, FactorsService, LLMUsageService
from alphapilot.services.errors import ForbiddenError, UnauthorizedError, ValidationServiceError
from alphapilot.services.ops import OpsQueryService
from alphapilot.services.paper_ab_query import PaperAbQueryService
from alphapilot.services.runs import RunsService


@dataclass
class AppContainer:
    """挂载在 app.state.container 上的进程级依赖容器。"""

    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    event_hub: EventHub
    auth: AuthService
    runs: RunsService
    approvals: PgApprovalService
    factors: FactorsService
    backtests: BacktestsService
    llm_usage: LLMUsageService
    admin: AdminService
    ops: OpsQueryService
    alt: AltQueryService
    paper_ab: PaperAbQueryService


def get_container(request: Request) -> AppContainer:
    container: AppContainer = request.app.state.container
    return container


ContainerDep = Annotated[AppContainer, Depends(get_container)]


async def get_session(container: ContainerDep) -> AsyncIterator[AsyncSession]:
    async with container.session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_principal(
    request: Request,
    session: SessionDep,
    container: ContainerDep,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> Principal:
    """统一鉴权入口：优先 X-API-Key，其次 httpOnly Cookie `ap_at`。"""
    if x_api_key:
        return await container.auth.authenticate_api_key(session, x_api_key)
    token = request.cookies.get("ap_at")
    if token:
        return await container.auth.authenticate_access_token(session, token)
    raise UnauthorizedError("缺少认证凭据（Cookie 或 X-API-Key）")


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def require_role(required: RoleName) -> Callable[..., Coroutine[Any, Any, Principal]]:
    """RBAC 依赖工厂（researcher < approver < admin）。"""

    async def _dep(principal: PrincipalDep) -> Principal:
        if not has_role(principal.role, required):
            raise ForbiddenError(f"当前角色 {principal.role} 无权执行此操作（需要 {required} 及以上）")
        return principal

    return _dep


ApproverDep = Annotated[Principal, Depends(require_role("approver"))]
AdminDep = Annotated[Principal, Depends(require_role("admin"))]


def parse_if_match(raw: str | None) -> int | None:
    """解析 If-Match 版本头（支持 `3`、`"3"`、`W/"3"`）。"""
    if raw is None or not raw.strip():
        return None
    s = raw.strip()
    if s.startswith("W/"):
        s = s[2:].strip()
    s = s.strip('"')
    if not s.isdigit():
        raise ValidationServiceError(f"无效的 If-Match 版本头：{raw}", error_type="invalid-if-match")
    return int(s)

"""因子库、回测、LLM 用量、通知流与管理后台路由（api.md §2.4–§2.9）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from alphapilot.api.deps import AdminDep, ContainerDep, PrincipalDep, SessionDep, parse_if_match
from alphapilot.services.auth import RoleName

router = APIRouter(prefix="/api/v1")


class FactorActionIn(BaseModel):
    rationale: str = Field(default="", max_length=500)


class CreateUserIn(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    display_name: str = Field(default="", max_length=64)
    password: str = Field(min_length=8, max_length=128)
    role: RoleName = "researcher"


class UpdateUserIn(BaseModel):
    role: RoleName | None = None
    is_active: bool | None = None
    display_name: str | None = Field(default=None, max_length=64)


class UpdateSettingIn(BaseModel):
    value: Any


# ---------- Factors ----------
@router.get("/factors", tags=["factors"])
async def list_factors(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    status: Annotated[str | None, Query()] = None,
    kind: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    return await container.factors.list_factors(session, status=status, kind=kind, limit=limit)


@router.get("/factors/{factor_id}", tags=["factors"])
async def get_factor(
    factor_id: int,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.factors.get_factor(session, factor_id=factor_id)


@router.post("/factors/{factor_id}/promote", status_code=202, tags=["factors"])
async def promote_factor(
    factor_id: int,
    request: Request,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    body: FactorActionIn | None = None,
) -> dict[str, Any]:
    return await container.factors.request_promote(
        session,
        factor_id=factor_id,
        principal=principal,
        rationale=body.rationale if body else "",
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/factors/{factor_id}/retire", status_code=202, tags=["factors"])
async def retire_factor(
    factor_id: int,
    request: Request,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    body: FactorActionIn | None = None,
) -> dict[str, Any]:
    return await container.factors.request_retire(
        session,
        factor_id=factor_id,
        principal=principal,
        rationale=body.rationale if body else "",
        request_id=getattr(request.state, "request_id", None),
    )


# ---------- Backtests ----------
@router.get("/backtests", tags=["backtests"])
async def list_backtests(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    run_id: Annotated[str | None, Query()] = None,
    window: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    return await container.backtests.list_backtests(session, run_id=run_id, window=window, limit=limit)


@router.get("/backtests/{backtest_id}", tags=["backtests"])
async def get_backtest(
    backtest_id: str,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.backtests.get_backtest(session, backtest_id=backtest_id)


# ---------- LLM Usage ----------
@router.get("/llm/usage", tags=["llm"])
async def get_llm_usage(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    since: Annotated[date | None, Query()] = None,
    run_id: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    return await container.llm_usage.get_usage(session, since=since, run_id=run_id)


# ---------- Notifications SSE ----------
@router.get("/notifications/stream", tags=["notifications"])
async def stream_notifications(
    request: Request,
    _principal: PrincipalDep,
    container: ContainerDep,
    heartbeat_s: Annotated[float, Query(ge=0.5, le=60.0)] = 15.0,
) -> StreamingResponse:
    async def _gen() -> AsyncIterator[str]:
        async with container.event_hub.subscribe_notifications() as queue:
            yield "retry: 3000\n\n"
            async with container.session_factory() as s:
                snap = await container.ops.get_notification_snapshot(s)
            yield f"event: snapshot\ndata: {json.dumps(snap, ensure_ascii=False, default=str)}\n\n"
            while not await request.is_disconnected():
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=heartbeat_s)
                    yield f"event: notification\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
                    async with container.session_factory() as s:
                        snap = await container.ops.get_notification_snapshot(s)
                    yield f"event: snapshot\ndata: {json.dumps(snap, ensure_ascii=False, default=str)}\n\n"
                except TimeoutError:
                    yield "event: heartbeat\ndata: {}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- Admin ----------
@router.get("/admin/users", tags=["admin"])
async def admin_list_users(
    _principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return {"items": await container.admin.list_users(session)}


@router.post("/admin/users", status_code=201, tags=["admin"])
async def admin_create_user(
    body: CreateUserIn,
    principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.auth.create_user(
        session,
        username=body.username,
        display_name=body.display_name or body.username,
        password=body.password,
        role=body.role,
        actor=principal.user_id,
    )


@router.patch("/admin/users/{user_id}", tags=["admin"])
async def admin_update_user(
    user_id: str,
    body: UpdateUserIn,
    request: Request,
    principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.admin.update_user(
        session,
        user_id=user_id,
        role=body.role,
        is_active=body.is_active,
        display_name=body.display_name,
        actor=principal.user_id,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/admin/jobs", tags=["admin"])
async def admin_list_jobs(
    _principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
    status: Annotated[str | None, Query()] = None,
    kind: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    return await container.admin.list_jobs(session, status=status, kind=kind, limit=limit, cursor=cursor)


@router.post("/admin/jobs/{job_id}/retry", tags=["admin"])
async def admin_retry_job(
    job_id: int,
    request: Request,
    principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.admin.retry_job(
        session,
        job_id=job_id,
        actor=principal.user_id,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/admin/settings", tags=["admin"])
async def admin_get_settings(
    _principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.admin.get_settings(session)


@router.patch("/admin/settings/{key}", tags=["admin"])
async def admin_update_setting(
    key: str,
    body: UpdateSettingIn,
    request: Request,
    principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> dict[str, Any]:
    return await container.admin.update_setting(
        session,
        key=key,
        value=body.value,
        if_match_version=parse_if_match(if_match),
        actor=principal.user_id,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/admin/audit/verify", tags=["admin"])
async def admin_verify_audit(
    _principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.admin.verify_audit(session)

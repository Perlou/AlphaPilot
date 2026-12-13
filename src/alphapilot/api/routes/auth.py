"""认证与个人凭据路由（/api/v1/auth/*、/api/v1/me*；api.md §2.1）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from alphapilot.api.deps import AppContainer, ContainerDep, PrincipalDep, SessionDep
from alphapilot.services.auth import RoleName
from alphapilot.services.errors import NotFoundError, UnauthorizedError

router = APIRouter(prefix="/api/v1", tags=["auth"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ApiKeyCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    role: RoleName | None = None
    scopes: list[str] = Field(default_factory=list)
    daily_trial_cap: int = Field(default=60, ge=0, le=500)
    expires_in_days: int | None = Field(default=90, ge=1, le=365)


def _set_auth_cookies(
    response: Response,
    *,
    container: AppContainer,
    access: str,
    refresh: str,
    csrf: str,
) -> None:
    s = container.settings
    response.set_cookie(
        key="ap_at",
        value=access,
        httponly=True,
        secure=s.cookie_secure,
        samesite=s.cookie_samesite,
        max_age=s.access_token_ttl_s,
        path="/",
    )
    response.set_cookie(
        key="ap_rt",
        value=refresh,
        httponly=True,
        secure=s.cookie_secure,
        samesite=s.cookie_samesite,
        max_age=s.refresh_token_ttl_s,
        path="/api/v1/auth",
    )
    response.set_cookie(
        key="ap_csrf",
        value=csrf,
        httponly=False,
        secure=s.cookie_secure,
        samesite=s.cookie_samesite,
        max_age=s.refresh_token_ttl_s,
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie("ap_at", path="/")
    response.delete_cookie("ap_rt", path="/api/v1/auth")
    response.delete_cookie("ap_csrf", path="/")


@router.post("/auth/login")
async def login(
    body: LoginIn,
    request: Request,
    response: Response,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    principal, access, refresh, csrf = await container.auth.login(
        session,
        username=body.username,
        password=body.password,
        request_id=getattr(request.state, "request_id", None),
    )
    _set_auth_cookies(response, container=container, access=access, refresh=refresh, csrf=csrf)
    return {
        "user": {
            "id": principal.user_id,
            "username": principal.username,
            "display_name": principal.display_name,
            "role": principal.role,
        },
        "csrf_token": csrf,
    }


@router.post("/auth/refresh")
async def refresh(
    request: Request,
    response: Response,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    rt = request.cookies.get("ap_rt")
    if not rt:
        raise UnauthorizedError("缺少 refresh token Cookie")
    principal, access, new_refresh, csrf = await container.auth.refresh(session, refresh_token=rt)
    _set_auth_cookies(response, container=container, access=access, refresh=new_refresh, csrf=csrf)
    return {
        "user": {
            "id": principal.user_id,
            "username": principal.username,
            "display_name": principal.display_name,
            "role": principal.role,
        },
        "csrf_token": csrf,
    }


@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, str]:
    await container.auth.logout(
        session,
        refresh_token=request.cookies.get("ap_rt"),
        actor=principal.user_id,
        request_id=getattr(request.state, "request_id", None),
    )
    _clear_auth_cookies(response)
    return {"status": "logged_out"}


@router.get("/me")
async def get_me(principal: PrincipalDep) -> dict[str, Any]:
    return {
        "id": principal.user_id,
        "username": principal.username,
        "display_name": principal.display_name,
        "role": principal.role,
        "auth_kind": principal.auth_kind,
        "scopes": sorted(principal.scopes),
    }


@router.get("/me/api-keys")
async def list_my_api_keys(
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    items = await container.auth.list_api_keys(session, user_id=principal.user_id)
    return {"items": items}


@router.post("/me/api-keys", status_code=201)
async def create_my_api_key(
    body: ApiKeyCreateIn,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.auth.create_api_key(
        session,
        user_id=principal.user_id,
        user_role=principal.role,
        name=body.name,
        role=body.role,
        scopes=body.scopes,
        daily_trial_cap=body.daily_trial_cap,
        expires_in_days=body.expires_in_days,
        actor=principal.user_id,
    )


@router.delete("/me/api-keys/{key_id}", status_code=204)
async def revoke_my_api_key(
    key_id: int,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> Response:
    ok = await container.auth.revoke_api_key(
        session,
        user_id=principal.user_id,
        key_id=key_id,
        is_admin=(principal.role == "admin"),
    )
    if not ok:
        raise NotFoundError(f"API Key 不存在或已吊销：{key_id}")
    return Response(status_code=204)

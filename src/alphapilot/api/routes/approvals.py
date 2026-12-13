"""审批中心路由（/api/v1/approvals/*；api.md §2.3）。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, Field

from alphapilot.api.deps import ApproverDep, ContainerDep, PrincipalDep, SessionDep, parse_if_match

router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str = Field(min_length=1, max_length=1000)
    selected_candidate_keys: list[str] = Field(default_factory=list)
    names: dict[str, str] = Field(default_factory=dict)


@router.get("")
async def list_approvals(
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    status: Annotated[str | None, Query()] = None,
    kind: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    return await container.approvals.list_approvals(
        session,
        status=status,
        kind=kind,
        limit=limit,
        cursor=cursor,
        viewer=principal,
    )


@router.get("/{approval_id}")
async def get_approval(
    approval_id: str,
    response: Response,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    apv = await container.approvals.get_approval(session, approval_id=approval_id, viewer=principal)
    response.headers["ETag"] = f'"{apv["version"]}"'
    return apv


@router.post("/{approval_id}/decision")
async def decide_approval(
    approval_id: str,
    body: DecisionIn,
    request: Request,
    response: Response,
    principal: ApproverDep,
    session: SessionDep,
    container: ContainerDep,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> dict[str, Any]:
    ver = parse_if_match(if_match)
    result = await container.approvals.decide(
        session,
        approval_id=approval_id,
        actor=principal,
        decision=body.decision,
        reason=body.reason,
        selected_candidate_keys=body.selected_candidate_keys,
        names=body.names,
        if_match_version=ver,
        require_if_match=True,
        request_id=getattr(request.state, "request_id", None),
        channel="api",
    )
    response.headers["ETag"] = f'"{result["version"]}"'
    return result

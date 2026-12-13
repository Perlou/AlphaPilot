"""研究任务与 SSE 事件流路由（/api/v1/runs/*；api.md §2.2 & §3）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from alphapilot.api.deps import ContainerDep, PrincipalDep, SessionDep
from alphapilot.services.idempotency import begin_idempotency, finish_idempotency

router = APIRouter(prefix="/api/v1/runs", tags=["runs"])

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


class CreateRunIn(BaseModel):
    goal: str = Field(min_length=4, max_length=500)
    snapshot_id: str | None = None
    split_id: str | None = None
    max_trials: int = Field(default=30, ge=1, le=200)
    max_llm_usd: float = Field(default=5.0, gt=0, le=100.0)
    horizon: int = Field(default=5, ge=1, le=60)
    sample_every: int = Field(default=5, ge=1, le=60)
    holdout_limit: int = Field(default=2, ge=1, le=10)
    llm_overrides: dict[str, str] = Field(default_factory=dict)


class CancelRunIn(BaseModel):
    reason: str = Field(default="用户取消研究任务", max_length=200)


def _format_sse(event: str, data: dict[str, Any], *, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False, default=str)}")
    return "\n".join(lines) + "\n\n"


@router.post("", status_code=202)
async def create_run(
    body: CreateRunIn,
    request: Request,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> Response:
    payload_dict = body.model_dump()
    if idempotency_key:
        hit = await begin_idempotency(
            session,
            principal_id=principal.principal_id,
            key=idempotency_key,
            method="POST",
            path=request.url.path,
            body=payload_dict,
        )
        if hit is not None:
            return JSONResponse(status_code=hit.status_code, content=hit.body)

    run = await container.runs.create_run(
        session,
        principal=principal,
        goal=body.goal,
        snapshot_id=body.snapshot_id,
        split_id=body.split_id,
        max_trials=body.max_trials,
        max_llm_usd=body.max_llm_usd,
        horizon=body.horizon,
        sample_every=body.sample_every,
        holdout_limit=body.holdout_limit,
        llm_overrides=body.llm_overrides,
        request_id=getattr(request.state, "request_id", None),
    )
    if idempotency_key:
        await finish_idempotency(
            session,
            principal_id=principal.principal_id,
            key=idempotency_key,
            status_code=202,
            body=run,
        )
    return JSONResponse(status_code=202, content=run, headers={"ETag": f'"{run["version"]}"'})


@router.get("")
async def list_runs(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    status: Annotated[str | None, Query()] = None,
    created_by: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    return await container.runs.list_runs(session, status=status, created_by=created_by, limit=limit, cursor=cursor)


@router.get("/{run_id}")
async def get_run(
    run_id: str,
    response: Response,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    run = await container.runs.get_run(session, run_id=run_id)
    response.headers["ETag"] = f'"{run["version"]}"'
    return run


@router.get("/{run_id}/trials")
async def list_run_trials(
    run_id: str,
    response: Response,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    window: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    items, redacted = await container.runs.list_run_trials(session, run_id=run_id, principal=principal, window=window)
    if redacted:
        response.headers["X-Redacted"] = "holdout"
    return {"items": items, "redacted": redacted}


@router.get("/{run_id}/report")
async def get_run_report(
    run_id: str,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.runs.get_run_report(session, run_id=run_id)


@router.post("/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    request: Request,
    principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    body: CancelRunIn | None = None,
) -> dict[str, Any]:
    return await container.runs.cancel_run(
        session,
        run_id=run_id,
        principal=principal,
        reason=(body.reason if body is not None else "用户取消研究任务"),
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/{run_id}/events")
async def stream_run_events(
    run_id: str,
    request: Request,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    last_event_id_q: Annotated[int | None, Query(alias="last_event_id", ge=0)] = None,
    last_event_id_h: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    heartbeat_s: Annotated[float, Query(ge=0.5, le=60.0)] = 15.0,
) -> Response:
    """研究任务 SSE 实时事件流（NOTIFY/LISTEN 唤醒 + Last-Event-ID 断线补发 + 终态 204）。"""
    last_id = 0
    if last_event_id_q is not None:
        last_id = last_event_id_q
    elif last_event_id_h and last_event_id_h.strip().isdigit():
        last_id = int(last_event_id_h.strip())

    initial_run = await container.runs.get_run(session, run_id=run_id)
    initial_events = await container.runs.list_run_events_after(session, run_id=run_id, after_id=last_id, limit=1)
    if initial_run["status"] in _TERMINAL_STATUSES and not initial_events:
        return Response(status_code=204)

    async def _gen() -> AsyncIterator[str]:
        nonlocal last_id
        async with container.event_hub.subscribe_run(run_id) as queue:
            yield "retry: 3000\n\n"
            if initial_run["status"] not in _TERMINAL_STATUSES:
                yield _format_sse(
                    "status",
                    {
                        "run_id": run_id,
                        "status": initial_run["status"],
                        "outcome": initial_run["outcome"],
                    },
                )

            while True:
                async with container.session_factory() as s:
                    batch = await container.runs.list_run_events_after(s, run_id=run_id, after_id=last_id, limit=500)
                for ev in batch:
                    last_id = int(ev["id"])
                    yield _format_sse(ev["type"], ev, event_id=last_id)
                if len(batch) < 500:
                    break

            async with container.session_factory() as s:
                cur_run = await container.runs.get_run(s, run_id=run_id)
            last_status = cur_run["status"]
            if last_status in _TERMINAL_STATUSES:
                yield _format_sse(
                    "status",
                    {"run_id": run_id, "status": last_status, "outcome": cur_run["outcome"]},
                )
                return

            while not await request.is_disconnected():
                try:
                    await asyncio.wait_for(queue.get(), timeout=heartbeat_s)
                except TimeoutError:
                    yield _format_sse("heartbeat", {"run_id": run_id})
                async with container.session_factory() as s:
                    while True:
                        batch = await container.runs.list_run_events_after(
                            s, run_id=run_id, after_id=last_id, limit=500
                        )
                        for ev in batch:
                            last_id = int(ev["id"])
                            yield _format_sse(ev["type"], ev, event_id=last_id)
                        if len(batch) < 500:
                            break
                    cur_run = await container.runs.get_run(s, run_id=run_id)
                if cur_run["status"] != last_status:
                    last_status = cur_run["status"]
                    yield _format_sse(
                        "status",
                        {"run_id": run_id, "status": last_status, "outcome": cur_run["outcome"]},
                    )
                if last_status in _TERMINAL_STATUSES:
                    return

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

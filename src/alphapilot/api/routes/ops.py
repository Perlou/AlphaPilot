"""快照、模型路由、流水线、模拟盘、Kill-switch、告警与日报路由（严守 R9）。"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from alphapilot.api.deps import AdminDep, ApproverDep, ContainerDep, PrincipalDep, SessionDep

router = APIRouter(prefix="/api/v1")


class KillSwitchActionIn(BaseModel):
    scope: str = Field(default="global", max_length=64)
    reason: str = Field(min_length=5, max_length=500)


class PaperAbCreateIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    champion_sv_id: str = Field(min_length=3, max_length=64)
    challenger_sv_id: str = Field(min_length=3, max_length=64)
    mode: Literal["forward", "replay"] = "forward"
    initial_cash: float = Field(default=1_000_000.0, gt=0)
    notes: str = Field(default="", max_length=500)
    champion_account_id: str | None = Field(default=None, max_length=32)
    challenger_account_id: str | None = Field(default=None, max_length=32)


@router.get("/snapshots", tags=["snapshots"])
async def list_snapshots(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.ops.list_snapshots_and_splits(session)


@router.get("/settings/llm-routing", tags=["settings"])
async def get_llm_routing(
    _principal: PrincipalDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return container.ops.get_llm_routing()


@router.get("/pipeline/runs", tags=["pipeline"])
async def list_pipeline_runs(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    trade_date: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    return await container.ops.list_pipeline_runs(session, trade_date=trade_date, limit=limit)


@router.get("/ops/kill-switch", tags=["ops"])
async def get_kill_switch(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    scope: Annotated[str, Query()] = "global",
) -> dict[str, Any]:
    return await container.ops.get_kill_switch(session, scope=scope)


@router.post("/ops/kill-switch/engage", tags=["ops"])
async def engage_kill_switch(
    body: KillSwitchActionIn,
    request: Request,
    principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.ops.engage_kill_switch(
        session,
        scope=body.scope,
        reason=body.reason,
        principal=principal,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/ops/kill-switch/release-request", status_code=202, tags=["ops"])
async def request_release_kill_switch(
    body: KillSwitchActionIn,
    request: Request,
    principal: AdminDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.ops.request_release_kill_switch(
        session,
        scope=body.scope,
        reason=body.reason,
        principal=principal,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/strategy-versions", tags=["paper"])
async def list_strategy_versions(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    return await container.paper_ab.list_strategy_versions(session, limit=limit)


@router.get("/paper/accounts", tags=["paper"])
async def list_paper_accounts(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.ops.list_paper_accounts(session)


@router.get("/paper/ab", tags=["paper"])
async def list_paper_ab_experiments(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    return await container.paper_ab.list_experiments(session, limit=limit)


@router.post("/paper/ab", status_code=201, tags=["paper"])
async def create_paper_ab_experiment(
    body: PaperAbCreateIn,
    request: Request,
    principal: ApproverDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.paper_ab.create_experiment(
        session,
        name=body.name,
        champion_sv_id=body.champion_sv_id,
        challenger_sv_id=body.challenger_sv_id,
        mode=body.mode,
        initial_cash=body.initial_cash,
        notes=body.notes,
        principal=principal,
        champion_account_id=body.champion_account_id,
        challenger_account_id=body.challenger_account_id,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/paper/compare", tags=["paper"])
async def compare_paper_accounts(
    a: Annotated[str, Query(min_length=3, max_length=32, description="Champion 模拟盘账户 ID")],
    b: Annotated[str, Query(min_length=3, max_length=32, description="Challenger 模拟盘账户 ID")],
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    since: Annotated[date | None, Query(alias="from")] = None,
) -> dict[str, Any]:
    return await container.paper_ab.compare_accounts(session, account_a=a, account_b=b, since=since)


@router.get("/paper/{account_id}/nav", tags=["paper"])
async def get_paper_nav(
    account_id: str,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    since: Annotated[date | None, Query(alias="from")] = None,
) -> dict[str, Any]:
    return await container.ops.get_paper_nav(session, account_id=account_id, since=since)


@router.get("/paper/{account_id}/positions", tags=["paper"])
async def get_paper_positions(
    account_id: str,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    trade_date: Annotated[date | None, Query(alias="date")] = None,
) -> dict[str, Any]:
    return await container.ops.get_paper_positions(session, account_id=account_id, trade_date=trade_date)


@router.get("/paper/{account_id}/orders", tags=["paper"])
async def get_paper_orders(
    account_id: str,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    trade_date: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    return await container.ops.get_paper_orders(session, account_id=account_id, trade_date=trade_date, limit=limit)


@router.get("/paper/{account_id}/trades", tags=["paper"])
async def get_paper_trades(
    account_id: str,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    trade_date: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    return await container.ops.get_paper_trades(session, account_id=account_id, trade_date=trade_date, limit=limit)


@router.get("/paper/{account_id}/reconciliation", tags=["paper"])
async def get_paper_reconciliation(
    account_id: str,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.ops.get_paper_reconciliation(session, account_id=account_id)


@router.get("/alerts", tags=["alerts"])
async def list_alerts(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    status: Annotated[str | None, Query()] = None,
    severity: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    return await container.ops.list_alerts(session, status=status, severity=severity, limit=limit)


@router.post("/alerts/{alert_id}/ack", tags=["alerts"])
async def ack_alert(
    alert_id: int,
    request: Request,
    principal: ApproverDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.ops.ack_alert(
        session,
        alert_id=alert_id,
        principal=principal,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/reports/daily", tags=["reports"])
async def list_daily_reports(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> dict[str, Any]:
    return await container.ops.list_daily_reports(session, limit=limit)


@router.get("/reports/daily/{trade_date}", tags=["reports"])
async def get_daily_report(
    trade_date: date,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.ops.get_daily_report(session, trade_date=trade_date)

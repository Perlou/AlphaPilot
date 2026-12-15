"""M8 另类数据与 Point-in-Time 研报 RAG 只读 API 路由（严守 R9）。"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from alphapilot.api.deps import ContainerDep, PrincipalDep, SessionDep

router = APIRouter(prefix="/api/v1/alt", tags=["alt"])

AltDocType = Literal["news", "announcement", "report"]


def _default_doc_types() -> list[AltDocType]:
    return ["report"]


class AltRagSearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=300, description="检索关键词或自然语言查询")
    as_of: str | None = Field(
        default=None,
        description="Point-in-Time 截止时间（YYYY-MM-DD 按当日 15:00+08:00 截断，或带时区 ISO 时间戳）",
    )
    symbol: str | None = Field(default=None, max_length=16, description="可选 6 位股票代码")
    doc_types: list[AltDocType] = Field(default_factory=_default_doc_types, min_length=1, max_length=3)
    top_k: int = Field(default=5, ge=1, le=20)


@router.get("/summary")
async def get_alt_summary(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.alt.get_summary(session)


@router.get("/documents")
async def list_alt_documents(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    doc_type: Annotated[AltDocType | None, Query()] = None,
    symbol: Annotated[str | None, Query(max_length=16)] = None,
    scorer_id: Annotated[str, Query(max_length=80)] = "lexicon_v1",
    since: Annotated[date | None, Query(alias="from")] = None,
    until: Annotated[date | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    return await container.alt.list_documents(
        session,
        doc_type=doc_type,
        symbol=symbol,
        scorer_id=scorer_id,
        since=since,
        until=until,
        limit=limit,
    )


@router.get("/sentiment/daily")
async def get_alt_daily_sentiment(
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
    scorer_id: Annotated[str, Query(max_length=80)] = "lexicon_v1",
    symbol: Annotated[str | None, Query(max_length=16)] = None,
    limit: Annotated[int, Query(ge=1, le=365)] = 90,
) -> dict[str, Any]:
    return await container.alt.get_daily_sentiment(
        session,
        scorer_id=scorer_id,
        symbol=symbol,
        limit=limit,
    )


@router.post("/rag/search")
async def search_alt_rag(
    body: AltRagSearchIn,
    _principal: PrincipalDep,
    session: SessionDep,
    container: ContainerDep,
) -> dict[str, Any]:
    return await container.alt.search_reports_pit(
        session,
        query=body.query,
        as_of=body.as_of,
        symbol=body.symbol,
        doc_types=body.doc_types,
        top_k=body.top_k,
    )

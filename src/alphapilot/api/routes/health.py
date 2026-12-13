"""健康检查与 Prometheus 指标路由（/healthz、/readyz、/metrics）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from alphapilot import __version__
from alphapilot.api.deps import ContainerDep
from alphapilot.api.errors import problem_response
from alphapilot.db.engine import check_db_async

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@router.get("/readyz")
async def readyz(container: ContainerDep) -> Any:
    try:
        db_info = await check_db_async(container.engine)
        return {"status": "ready", "version": __version__, "db": db_info}
    except Exception as exc:
        return problem_response(
            status=503,
            error_type="not-ready",
            title="服务尚未就绪",
            detail=f"数据库连接失败：{exc}",
            instance="/readyz",
        )


@router.get("/metrics")
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

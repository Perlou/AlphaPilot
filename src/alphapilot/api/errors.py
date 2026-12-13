"""RFC 9457 application/problem+json 错误响应与全局异常处理器（api.md §1.3）。"""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from alphapilot.services.errors import ServiceError

_LOG = structlog.get_logger(__name__)
PROBLEM_CONTENT_TYPE = "application/problem+json"
ERROR_TYPE_BASE = "https://alphapilot.local/errors"


def problem_response(
    *,
    status: int,
    error_type: str,
    title: str,
    detail: str,
    instance: str,
    request_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"{ERROR_TYPE_BASE}/{error_type}",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": instance,
    }
    if request_id:
        body["request_id"] = request_id
    if extra:
        body.update(extra)
    return JSONResponse(status_code=status, content=body, media_type=PROBLEM_CONTENT_TYPE)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ServiceError)
    async def _handle_service_error(request: Request, exc: ServiceError) -> JSONResponse:
        return problem_response(
            status=exc.status,
            error_type=exc.error_type,
            title=exc.title,
            detail=exc.detail,
            instance=str(request.url.path),
            request_id=getattr(request.state, "request_id", None),
            extra=exc.extra,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return problem_response(
            status=422,
            error_type="validation-error",
            title="请求参数校验失败",
            detail="请求参数格式或取值不合法",
            instance=str(request.url.path),
            request_id=getattr(request.state, "request_id", None),
            extra={"errors": exc.errors()},
        )

    @app.exception_handler(HTTPException)
    async def _handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        return problem_response(
            status=exc.status_code,
            error_type=f"http-{exc.status_code}",
            title="HTTP 错误",
            detail=str(exc.detail),
            instance=str(request.url.path),
            request_id=getattr(request.state, "request_id", None),
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(request: Request, _exc: Exception) -> JSONResponse:
        req_id = getattr(request.state, "request_id", None)
        _LOG.exception("api.unhandled_exception", path=str(request.url.path), request_id=req_id)
        return problem_response(
            status=500,
            error_type="internal-error",
            title="服务器内部错误",
            detail="处理请求时发生未预期异常",
            instance=str(request.url.path),
            request_id=req_id,
        )

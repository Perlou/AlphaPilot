"""FastAPI 中间件：X-Request-ID、Prometheus 指标与 Cookie 双重提交 CSRF 防护（api.md §1.2）。"""

from __future__ import annotations

import secrets
import time
import uuid

from prometheus_client import Counter, Histogram
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from alphapilot.api.errors import problem_response

HTTP_REQUESTS_TOTAL = Counter(
    "ap_http_requests_total",
    "HTTP 请求总数",
    ["method", "path", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "ap_http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["method", "path"],
)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_CSRF_EXEMPT_PATHS = frozenset({"/api/v1/auth/login", "/api/v1/auth/refresh"})


class RequestContextMiddleware(BaseHTTPMiddleware):
    """注入 X-Request-ID 并记录 Prometheus 请求指标。"""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = req_id
        t0 = time.perf_counter()
        response = await call_next(request)
        elapsed = time.perf_counter() - t0
        response.headers["X-Request-ID"] = req_id
        route = request.scope.get("route")
        path_tpl = getattr(route, "path", request.url.path)
        HTTP_REQUESTS_TOTAL.labels(request.method, path_tpl, str(response.status_code)).inc()
        HTTP_REQUEST_DURATION.labels(request.method, path_tpl).observe(elapsed)
        return response


class CSRFMiddleware(BaseHTTPMiddleware):
    """Web Cookie 认证下的双重提交 CSRF 校验（API Key 与安全方法豁免）。"""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if (
            request.method not in _SAFE_METHODS
            and request.url.path not in _CSRF_EXEMPT_PATHS
            and not request.headers.get("X-API-Key")
            and request.cookies.get("ap_at")
        ):
            cookie_csrf = request.cookies.get("ap_csrf") or ""
            header_csrf = request.headers.get("X-CSRF-Token") or ""
            if not cookie_csrf or not header_csrf or not secrets.compare_digest(cookie_csrf, header_csrf):
                return problem_response(
                    status=403,
                    error_type="csrf-failed",
                    title="CSRF 校验失败",
                    detail="缺少或无效的 X-CSRF-Token 请求头",
                    instance=str(request.url.path),
                    request_id=getattr(request.state, "request_id", None),
                )
        return await call_next(request)

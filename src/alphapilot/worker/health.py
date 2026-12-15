"""Worker 轻量级 HTTP 健康探针与 Prometheus 指标服务（:9101/healthz & :9101/metrics）。

对应 architecture.md §6.1 与 api.md §8：
- 仅使用标准库 asyncio 与 prometheus_client，不引入 FastAPI/ASGI，严守 L0 分层契约。
- `GET /healthz`：检查 Worker 主循环心跳是否在阈值内（默认 30 秒）且 Postgres 可达。
- `GET /metrics`：返回 prometheus_client 暴露的指标文本。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

_LOG = structlog.get_logger(__name__)


@dataclass(frozen=True)
class WorkerHealthSnapshot:
    """单次健康探针快照。"""

    ok: bool
    worker_id: str
    inflight: int
    last_tick_age_s: float
    db_ok: bool
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "ok" if self.ok else "unhealthy",
            "worker_id": self.worker_id,
            "inflight": self.inflight,
            "last_tick_age_s": round(self.last_tick_age_s, 3),
            "db": "ok" if self.db_ok else "error",
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload


HealthCheckFn = Callable[[], Awaitable[WorkerHealthSnapshot]]


def _build_http_response(status_line: str, content_type: str, body: bytes) -> bytes:
    header = (
        f"HTTP/1.1 {status_line}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return header + body


def parse_request_target(request_line: bytes) -> tuple[str, str]:
    """解析 HTTP 请求行，返回 (method, path)。"""
    text = request_line.decode("latin-1", errors="replace").strip()
    parts = text.split(" ")
    if len(parts) < 2:
        return "", ""
    method = parts[0].upper()
    path = parts[1].split("?", 1)[0]
    return method, path


class WorkerHealthServer:
    """运行在 Worker 进程内的纯 asyncio 探针 HTTP 服务。"""

    def __init__(
        self,
        *,
        host: str = "0.0.0.0",  # noqa: S104
        port: int = 9101,
        check_fn: HealthCheckFn,
    ) -> None:
        self._host = host
        self._port = port
        self._check_fn = check_fn
        self._server: asyncio.Server | None = None

    @property
    def bound_port(self) -> int | None:
        if self._server is None or not self._server.sockets:
            return None
        sockname = self._server.sockets[0].getsockname()
        return int(sockname[1])

    async def handle_request(self, method: str, path: str) -> tuple[str, str, bytes]:
        """纯函数式路由分发（便于不绑端口的单测直接调用）。"""
        if method != "GET":
            body = json.dumps({"error": "method_not_allowed"}).encode("utf-8")
            return "405 Method Not Allowed", "application/json; charset=utf-8", body

        if path == "/healthz":
            snap = await self._check_fn()
            status = "200 OK" if snap.ok else "503 Service Unavailable"
            body = json.dumps(snap.to_dict(), ensure_ascii=False).encode("utf-8")
            return status, "application/json; charset=utf-8", body

        if path == "/metrics":
            return "200 OK", CONTENT_TYPE_LATEST, generate_latest()

        body = json.dumps({"error": "not_found"}).encode("utf-8")
        return "404 Not Found", "application/json; charset=utf-8", body

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not request_line:
                return
            # 读完剩余请求头直到空行
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
            method, path = parse_request_target(request_line)
            status, ctype, body = await self.handle_request(method, path)
            writer.write(_build_http_response(status, ctype, body))
            await writer.drain()
        except (TimeoutError, ConnectionError):
            pass
        except Exception as exc:
            _LOG.warning("worker.health_http_error", error=str(exc))
            with contextlib.suppress(Exception):
                body = json.dumps({"status": "error", "detail": str(exc)}).encode("utf-8")
                writer.write(_build_http_response("500 Internal Server Error", "application/json; charset=utf-8", body))
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self._host, self._port)
        _LOG.info("worker.health_started", host=self._host, port=self.bound_port)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

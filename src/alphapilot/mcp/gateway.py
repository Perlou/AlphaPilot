"""MCPGateway：通过 MCP ClientSession 调用远端/进程外 MCPServer（用于 parity 测试，tools-and-mcp.md §1 & §2.4）。"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

from mcp.client.session import ClientSession
from mcp.types import TextContent

from alphapilot.tools.errors import (
    GUARDRAIL_ERROR_MAP,
    ProfileForbidden,
    RedactionViolation,
    ToolErrorCode,
    ToolFailure,
)
from alphapilot.tools.models import ToolErrorInfo, ToolMeta, ToolProfile, ToolRegistry, ToolResult, ToolSpec


class MCPGateway:
    """基于 MCP ClientSession 的异步网关适配，将 CallToolResult 还原为标准 ToolResult。"""

    def __init__(self, session: ClientSession, registry: ToolRegistry) -> None:
        self._session = session
        self._registry = registry

    def list_tools(self, profile: ToolProfile) -> list[ToolSpec]:
        return self._registry.list_tools(profile)

    async def acall(self, name: str, params: Mapping[str, Any]) -> ToolResult:
        t0 = time.perf_counter()
        try:
            spec = self._registry.resolve(name)
            canonical = spec.name
            wire = spec.wire_name
        except KeyError:
            canonical = name
            wire = name.replace(".", "_")

        raw = await self._session.call_tool(wire, dict(params))
        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        if raw.is_error:
            text_parts = [c.text for c in raw.content if isinstance(c, TextContent)]
            joined = "\n".join(text_parts).strip()
            err_info: ToolErrorInfo
            json_candidate = joined
            if "{" in joined and "}" in joined:
                json_candidate = joined[joined.index("{") : joined.rindex("}") + 1]
            try:
                parsed = json.loads(json_candidate)
                err_info = ToolErrorInfo.model_validate(parsed)
            except Exception:
                err_info = ToolErrorInfo(code=ToolErrorCode.INTERNAL, message=joined or "MCP tool error")
            return ToolResult(
                ok=False,
                data=None,
                error=err_info,
                warnings=[],
                trial_id=None,
                meta=ToolMeta(tool=canonical, duration_ms=elapsed_ms, counted_trial=False),
            )

        data: dict[str, Any] | None = None
        if raw.structured_content is not None:
            data = dict(raw.structured_content)
        else:
            text_parts = [c.text for c in raw.content if isinstance(c, TextContent)]
            if text_parts:
                loaded = json.loads("\n".join(text_parts))
                if isinstance(loaded, dict):
                    data = loaded

        trial_id: int | None = None
        if data is not None:
            raw_tid = data.get("bt_trial_id") if "bt_trial_id" in data else data.get("trial_id")
            if isinstance(raw_tid, int):
                trial_id = raw_tid

        return ToolResult(
            ok=True,
            data=data,
            error=None,
            warnings=[],
            trial_id=trial_id,
            meta=ToolMeta(tool=canonical, duration_ms=elapsed_ms, counted_trial=trial_id is not None),
        )

    async def acall_or_raise(self, name: str, params: Mapping[str, Any]) -> ToolResult:
        res = await self.acall(name, params)
        if res.ok:
            return res
        assert res.error is not None  # noqa: S101
        err_info = res.error
        guard_cls = GUARDRAIL_ERROR_MAP.get(err_info.code)
        if guard_cls is not None:
            if guard_cls in (ProfileForbidden, RedactionViolation):
                raise guard_cls(err_info.message, details=err_info.details)
            raise guard_cls(err_info.message, code=err_info.code, details=err_info.details)
        raise ToolFailure(
            err_info.message,
            code=err_info.code,
            retryable=err_info.retryable,
            details=err_info.details,
        )

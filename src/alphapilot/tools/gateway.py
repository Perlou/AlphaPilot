"""ToolGateway 协议与 InProcessGateway 实现（tools-and-mcp.md §2.4、§4.2）。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import time
from collections.abc import Mapping
from typing import Any, Protocol

import structlog
from pydantic import ValidationError

from alphapilot.core.errors import GuardrailError
from alphapilot.tools.context import BudgetView, ToolContext
from alphapilot.tools.errors import (
    GUARDRAIL_ERROR_MAP,
    RETRYABLE_ERROR_CODES,
    ApprovalForbidden,
    ProfileForbidden,
    RateLimitExceeded,
    RedactionViolation,
    ToolErrorCode,
    ToolFailure,
)
from alphapilot.tools.guards import enforce_resource_limits, redact
from alphapilot.tools.models import (
    ToolErrorInfo,
    ToolMeta,
    ToolProfile,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    make_budget_dict,
)

logger = structlog.get_logger(__name__)


class ToolGateway(Protocol):
    """所有调用方（Agent、ReAct、MCP）访问研究与运维工具的唯一入口。"""

    def list_tools(self, profile: ToolProfile) -> list[ToolSpec]: ...

    def call(self, name: str, params: Mapping[str, Any], ctx: ToolContext) -> ToolResult: ...

    def call_or_raise(self, name: str, params: Mapping[str, Any], ctx: ToolContext) -> ToolResult: ...


def _params_digest(params: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(params), sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _summarize_call(spec: ToolSpec, params: Mapping[str, Any], res: ToolResult) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "tool": spec.name,
        "ok": res.ok,
        "duration_ms": res.meta.duration_ms,
        "counted_trial": res.meta.counted_trial,
        "trial_id": res.trial_id,
        "redactions": res.meta.redactions,
        "truncated": res.meta.truncated,
        "params_digest": _params_digest(params),
    }
    if "expr" in params and isinstance(params["expr"], str):
        summary["expr"] = params["expr"]
    if res.error is not None:
        summary["error_code"] = res.error.code
    return summary


def _run_with_timeout(spec: ToolSpec, ctx: ToolContext, validated_params: Any) -> ToolResult:
    """按 G6 超时约束执行工具；超时抛 TimeoutError。"""
    if spec.timeout_s <= 0:
        return spec.fn(ctx, validated_params)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(spec.fn, ctx, validated_params)
    try:
        return fut.result(timeout=spec.timeout_s)
    except concurrent.futures.TimeoutError as exc:
        fut.cancel()
        raise TimeoutError(f"工具 {spec.name} 执行超时（上限 {spec.timeout_s:g}s）") from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


class InProcessGateway:
    """进程内统一网关：鉴权 profile、schema 校验、G1–G6 护栏、脱敏与审计事件。"""

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    def list_tools(self, profile: ToolProfile) -> list[ToolSpec]:
        return self.registry.list_tools(profile)

    def _current_budget(self, ctx: ToolContext) -> dict[str, Any]:
        used, limit = ctx.ledger.run_usage(ctx.run_id)
        return make_budget_dict(
            BudgetView(
                trials_max=limit,
                trials_used=used,
                llm_usd_max=ctx.budget.llm_usd_max,
                llm_usd_used=ctx.budget.llm_usd_used,
            )
        )

    def _make_error_result(
        self,
        *,
        tool_name: str,
        code: str,
        message: str,
        ctx: ToolContext,
        t0: float,
        details: dict[str, Any] | None = None,
        retryable: bool | None = None,
    ) -> ToolResult:
        is_retryable = retryable if retryable is not None else (code in RETRYABLE_ERROR_CODES)
        raw = ToolResult(
            ok=False,
            data=None,
            error=ToolErrorInfo(
                code=code,
                message=message,
                retryable=is_retryable,
                details=dict(details) if details is not None else {},
            ),
            warnings=[],
            trial_id=None,
            meta=ToolMeta(
                tool=tool_name,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                counted_trial=False,
                budget_after=self._current_budget(ctx),
            ),
        )
        # G5：失败路径同样执行脱敏
        return redact(raw, ctx)

    def _record_guardrail_block(
        self,
        *,
        tool_name: str,
        params: Mapping[str, Any],
        ctx: ToolContext,
        err: GuardrailError,
    ) -> None:
        ctx.services.events.emit(
            run_id=ctx.run_id,
            node=ctx.node,
            event_type="guardrail",
            payload={
                "code": err.code,
                "severity": err.severity,
                "tool": tool_name,
                "actor": ctx.actor.id,
                "message": str(err),
            },
        )
        ctx.services.audit.record(
            actor=ctx.actor.id,
            action="guardrail.block",
            subject=tool_name,
            after={
                "code": err.code,
                "severity": err.severity,
                "params_digest": _params_digest(params),
            },
        )

    def call(self, name: str, params: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        t0 = time.perf_counter()
        try:
            spec = self.registry.resolve(name)
        except KeyError:
            err = ProfileForbidden(
                f"未知工具或当前 profile 无权访问：{name}",
                details={"tool": name, "profile": ctx.profile},
            )
            self._record_guardrail_block(tool_name=name, params=params, ctx=ctx, err=err)
            return self._make_error_result(
                tool_name=name,
                code=ToolErrorCode.PROFILE_FORBIDDEN,
                message=str(err),
                ctx=ctx,
                t0=t0,
                details=err.details,
                retryable=False,
            )

        release_limit = None
        try:
            # 1. Profile 白名单校验
            ctx.require_profile(spec.profiles, spec.name)

            # 2. 输入 schema 严格校验（extra="forbid"）
            input_cls = spec.input_model_for(ctx.profile)
            try:
                validated = input_cls.model_validate(dict(params))
            except ValidationError as exc:
                res = self._make_error_result(
                    tool_name=spec.name,
                    code=ToolErrorCode.INVALID_PARAMS,
                    message=f"参数校验失败：{exc.errors()[0]['msg'] if exc.errors() else str(exc)}",
                    ctx=ctx,
                    t0=t0,
                    details={"error_count": exc.error_count()},
                    retryable=True,
                )
                ctx.services.events.emit(
                    run_id=ctx.run_id,
                    node=ctx.node,
                    event_type="tool",
                    payload=_summarize_call(spec, params, res),
                )
                return res

            # 3. G6 会话频率与并发限制
            if ctx.session_id is not None and ctx.services.session_limiter is not None:
                release_limit = ctx.services.session_limiter.acquire(
                    session_id=ctx.session_id,
                    counts_trial=spec.counts_trial,
                )

            # 4. 前置护栏
            for guard in spec.guards:
                guard.before(ctx, spec, validated)

            # 5. 超时受控执行
            res = _run_with_timeout(spec, ctx, validated)

            # 6. 输出 schema 校验（仅成功路径）
            if res.ok and res.data is not None:
                res = res.model_copy(
                    update={"data": spec.output_model.model_validate(res.data).model_dump(mode="json")}
                )

            # 7. G6 资源截断 + G5 输出脱敏（成功与失败双路径）
            res = enforce_resource_limits(res, max_items=spec.max_items)
            res = redact(res, ctx, free_text_fields=spec.free_text_fields)

            # 8. 后置护栏
            if res.ok:
                for guard in spec.guards:
                    guard.after(ctx, spec, res)

            # 9. 补全元信息（耗时与最新预算快照）
            final_meta = res.meta.model_copy(
                update={
                    "tool": spec.name,
                    "duration_ms": int((time.perf_counter() - t0) * 1000),
                    "budget_after": self._current_budget(ctx),
                }
            )
            res = res.model_copy(update={"meta": final_meta})

            ctx.services.events.emit(
                run_id=ctx.run_id,
                node=ctx.node,
                event_type="tool",
                payload=_summarize_call(spec, params, res),
            )
            return res

        except GuardrailError as err:
            self._record_guardrail_block(tool_name=spec.name, params=params, ctx=ctx, err=err)
            return self._make_error_result(
                tool_name=spec.name,
                code=err.code,
                message=str(err),
                ctx=ctx,
                t0=t0,
                details=err.details,
                retryable=err.retryable,
            )
        except TimeoutError as err:
            res = self._make_error_result(
                tool_name=spec.name,
                code=ToolErrorCode.TIMEOUT,
                message=str(err),
                ctx=ctx,
                t0=t0,
                retryable=True,
            )
            ctx.services.events.emit(
                run_id=ctx.run_id,
                node=ctx.node,
                event_type="tool",
                payload=_summarize_call(spec, params, res),
            )
            return res
        except Exception:
            logger.exception("tool_internal_error", tool=spec.name, run_id=ctx.run_id, actor=ctx.actor.id)
            res = self._make_error_result(
                tool_name=spec.name,
                code=ToolErrorCode.INTERNAL,
                message="工具执行发生内部错误，详情请查看服务端日志",
                ctx=ctx,
                t0=t0,
                retryable=True,
            )
            ctx.services.events.emit(
                run_id=ctx.run_id,
                node=ctx.node,
                event_type="tool",
                payload=_summarize_call(spec, params, res),
            )
            return res
        finally:
            if release_limit is not None:
                release_limit()

    def call_or_raise(self, name: str, params: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        res = self.call(name, params, ctx)
        if res.ok:
            return res
        assert res.error is not None  # noqa: S101
        err_info = res.error
        guard_cls = GUARDRAIL_ERROR_MAP.get(err_info.code)
        if guard_cls is not None:
            if guard_cls in (ProfileForbidden, RedactionViolation, ApprovalForbidden, RateLimitExceeded):
                raise guard_cls(err_info.message, details=err_info.details)
            raise guard_cls(err_info.message, code=err_info.code, details=err_info.details)
        raise ToolFailure(
            err_info.message,
            code=err_info.code,
            retryable=err_info.retryable,
            details=err_info.details,
        )

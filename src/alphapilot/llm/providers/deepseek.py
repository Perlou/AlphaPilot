"""DeepSeek V4 官方 openai SDK 适配器（llm-router.md §5.1 & §12.1）。"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx
import openai

from alphapilot.llm.config import ProviderCfg
from alphapilot.llm.errors import (
    ProviderBadRequest,
    ProviderRateLimited,
    ProviderServerError,
    ProviderTimeout,
)
from alphapilot.llm.providers.base import (
    norm_openai_finish_reason,
    parse_openai_tool_calls,
    to_openai_messages,
    to_openai_tool,
)
from alphapilot.llm.strict import build_submit_tool
from alphapilot.llm.types import ChatRequest, ChatResponse, ReasoningTrace, Usage


def _usage_deepseek(raw_usage: Any) -> Usage:
    if raw_usage is None:
        return Usage()
    prompt_total = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
    cache_hit = int(getattr(raw_usage, "prompt_cache_hit_tokens", 0) or 0)
    cache_miss_raw = getattr(raw_usage, "prompt_cache_miss_tokens", None)
    cache_miss = int(cache_miss_raw) if cache_miss_raw is not None else max(0, prompt_total - cache_hit)
    output_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0)
    details = getattr(raw_usage, "completion_tokens_details", None)
    reasoning_tokens = int(getattr(details, "reasoning_tokens", 0) or 0) if details is not None else 0
    return Usage(
        input_cache_hit=cache_hit,
        input_cache_miss=cache_miss,
        output=output_tokens,
        reasoning=reasoning_tokens,
    )


def _extract_retry_after(exc: Exception) -> float | None:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


class DeepSeekProvider:
    """DeepSeek V4 适配器：直连（trust_env=False）、显式 thinking 与 reasoning_content 回传。"""

    name = "deepseek"

    def __init__(
        self,
        cfg: ProviderCfg,
        *,
        api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg = cfg
        key = api_key if api_key is not None else os.environ.get(cfg.api_key_env or "DEEPSEEK_API_KEY", "")
        http: Any = (
            http_client if http_client is not None else httpx.AsyncClient(trust_env=False, timeout=cfg.timeout_s)
        )
        self.client = openai.AsyncOpenAI(
            base_url=cfg.base_url or "https://api.deepseek.com",
            api_key=key or "missing-key",
            http_client=http,
            max_retries=0,
        )
        self.beta = openai.AsyncOpenAI(
            base_url=cfg.beta_base_url or "https://api.deepseek.com/beta",
            api_key=key or "missing-key",
            http_client=http,
            max_retries=0,
        )

    async def chat(self, req: ChatRequest) -> ChatResponse:  # noqa: PLR0912
        tools = list(req.tools)
        if req.mode == "strict_tool" and req.schema_model is not None:
            tools.append(build_submit_tool(req.schema_model))

        # 必须在追加 submit_tool 之后判断是否需要回传 reasoning_content
        need_rc = req.thinking.enabled and bool(tools)
        oai_messages = to_openai_messages(req.messages, include_reasoning=need_rc)

        kw: dict[str, Any] = {
            "model": req.model,
            "messages": oai_messages,
            "max_tokens": req.max_tokens,
            "timeout": req.timeout_s,
        }
        extra_body: dict[str, Any] = {
            "thinking": {"type": "enabled" if req.thinking.enabled else "disabled"},
        }
        if req.thinking.enabled:
            extra_body["reasoning_effort"] = req.thinking.effort
        elif req.temperature is not None:
            # 仅 thinking 关闭时才传 temperature（llm-router.md §12.1）
            kw["temperature"] = req.temperature

        if req.mode == "json_object":
            kw["response_format"] = {"type": "json_object"}
        if tools:
            kw["tools"] = [to_openai_tool(t, strict=(req.mode == "strict_tool")) for t in tools]
            kw["tool_choice"] = req.tool_choice

        client = self.beta if req.mode == "strict_tool" else self.client
        t0 = time.perf_counter()
        try:
            r = await client.chat.completions.create(**kw, extra_body=extra_body)
        except openai.RateLimitError as exc:
            raise ProviderRateLimited(str(exc), retry_after=_extract_retry_after(exc)) from exc
        except openai.APITimeoutError as exc:
            raise ProviderTimeout(str(exc)) from exc
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(str(exc)) from exc
        except openai.AuthenticationError as exc:
            raise ProviderBadRequest(str(exc), status_code=401) from exc
        except openai.PermissionDeniedError as exc:
            raise ProviderBadRequest(str(exc), status_code=403) from exc
        except openai.BadRequestError as exc:
            raise ProviderBadRequest(str(exc), status_code=400) from exc
        except openai.UnprocessableEntityError as exc:
            raise ProviderBadRequest(str(exc), status_code=422) from exc
        except openai.InternalServerError as exc:
            raise ProviderServerError(str(exc), status_code=getattr(exc, "status_code", 500) or 500) from exc
        except openai.APIStatusError as exc:
            code = int(getattr(exc, "status_code", 500) or 500)
            if code >= 500:
                raise ProviderServerError(str(exc), status_code=code) from exc
            raise ProviderBadRequest(str(exc), status_code=code) from exc
        except openai.APIConnectionError as exc:
            raise ProviderTimeout(str(exc)) from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        choice = r.choices[0]
        msg = choice.message
        rc_text = getattr(msg, "reasoning_content", None)
        reasoning = (
            ReasoningTrace(provider="deepseek", model=req.model, text=str(rc_text) if rc_text is not None else "")
            if req.thinking.enabled
            else None
        )
        return ChatResponse(
            content=msg.content,
            tool_calls=parse_openai_tool_calls(msg.tool_calls),
            reasoning=reasoning,
            finish_reason=norm_openai_finish_reason(choice.finish_reason),
            usage=_usage_deepseek(r.usage),
            model_version=r.model,
            request_id=r.id,
            latency_ms=latency_ms,
        )

"""Ollama 本地模型适配器（openai SDK 直连 + <think> 剥离，llm-router.md §5.3 & §12.3）。"""

from __future__ import annotations

import time
from typing import Any

import httpx
import openai

from alphapilot.llm.config import ProviderCfg
from alphapilot.llm.errors import ProviderBadRequest, ProviderServerError, ProviderTimeout
from alphapilot.llm.providers.base import (
    norm_openai_finish_reason,
    parse_openai_tool_calls,
    strip_think_tags,
    to_openai_messages,
    to_openai_tool,
)
from alphapilot.llm.types import ChatRequest, ChatResponse, ReasoningTrace, Usage


class OllamaProvider:
    """本地 Ollama 适配器：直连 localhost，不发送 thinking 参数，剥离 <think>…</think>。"""

    name = "ollama"

    def __init__(
        self,
        cfg: ProviderCfg,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg = cfg
        http: Any = (
            http_client if http_client is not None else httpx.AsyncClient(trust_env=False, timeout=cfg.timeout_s)
        )
        self.client = openai.AsyncOpenAI(
            base_url=cfg.base_url or "http://localhost:11434/v1",
            api_key=cfg.api_key_literal or "ollama",
            http_client=http,
            max_retries=0,
        )

    async def chat(self, req: ChatRequest) -> ChatResponse:
        kw: dict[str, Any] = {
            "model": req.model,
            "messages": to_openai_messages(req.messages, include_reasoning=False),
            "max_tokens": req.max_tokens,
            "timeout": req.timeout_s,
        }
        if req.temperature is not None:
            kw["temperature"] = req.temperature
        if req.mode == "json_object":
            kw["response_format"] = {"type": "json_object"}
        if req.tools:
            kw["tools"] = [to_openai_tool(t, strict=False) for t in req.tools]
            kw["tool_choice"] = req.tool_choice

        t0 = time.perf_counter()
        try:
            r = await self.client.chat.completions.create(**kw)
        except (openai.APITimeoutError, openai.APIConnectionError, httpx.TimeoutException) as exc:
            raise ProviderTimeout(str(exc)) from exc
        except openai.BadRequestError as exc:
            raise ProviderBadRequest(str(exc), status_code=400) from exc
        except openai.APIStatusError as exc:
            code = int(getattr(exc, "status_code", 500) or 500)
            if code >= 500:
                raise ProviderServerError(str(exc), status_code=code) from exc
            raise ProviderBadRequest(str(exc), status_code=code) from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        choice = r.choices[0]
        msg = choice.message
        raw_content = msg.content or ""
        cleaned, thought = strip_think_tags(raw_content)
        reasoning = ReasoningTrace(provider="ollama", model=req.model, text=thought) if thought else None
        raw_u = r.usage
        usage = Usage(
            input_cache_miss=int(getattr(raw_u, "prompt_tokens", 0) or 0) if raw_u is not None else 0,
            output=int(getattr(raw_u, "completion_tokens", 0) or 0) if raw_u is not None else 0,
        )
        return ChatResponse(
            content=cleaned if cleaned else None,
            tool_calls=parse_openai_tool_calls(msg.tool_calls),
            reasoning=reasoning,
            finish_reason=norm_openai_finish_reason(choice.finish_reason),
            usage=usage,
            model_version=r.model,
            request_id=r.id,
            latency_ms=latency_ms,
        )

"""Anthropic Claude 官方 SDK 适配器（llm-router.md §5.2 & §12.2）。"""

from __future__ import annotations

import os
import time
from typing import Any

import anthropic
import httpx2

from alphapilot.llm.config import ModelCfg, ProviderCfg
from alphapilot.llm.errors import (
    ProviderBadRequest,
    ProviderRateLimited,
    ProviderServerError,
    ProviderTimeout,
)
from alphapilot.llm.providers.base import norm_anthropic_stop_reason, to_anthropic_messages
from alphapilot.llm.strict import to_strict_schema
from alphapilot.llm.types import ChatRequest, ChatResponse, ReasoningTrace, ToolCall, Usage


def _usage_anthropic(raw_usage: Any) -> Usage:
    if raw_usage is None:
        return Usage()
    return Usage(
        input_cache_miss=int(getattr(raw_usage, "input_tokens", 0) or 0),
        input_cache_hit=int(getattr(raw_usage, "cache_read_input_tokens", 0) or 0),
        cache_write=int(getattr(raw_usage, "cache_creation_input_tokens", 0) or 0),
        output=int(getattr(raw_usage, "output_tokens", 0) or 0),
    )


def _extract_blocks(content_blocks: Any) -> tuple[str, list[ToolCall], list[dict[str, Any]]]:
    texts: list[str] = []
    tool_calls: list[ToolCall] = []
    thinking_blocks: list[dict[str, Any]] = []
    for block in content_blocks or []:
        btype = getattr(block, "type", None) or (block.get("type") if isinstance(block, dict) else None)
        if btype == "text":
            txt = getattr(block, "text", None) if not isinstance(block, dict) else block.get("text")
            if txt:
                texts.append(str(txt))
        elif btype == "tool_use":
            bid = getattr(block, "id", "") if not isinstance(block, dict) else block.get("id", "")
            bname = getattr(block, "name", "") if not isinstance(block, dict) else block.get("name", "")
            binp = getattr(block, "input", {}) if not isinstance(block, dict) else block.get("input", {})
            tool_calls.append(ToolCall(id=str(bid), name=str(bname), arguments=dict(binp) if binp else {}))
        elif btype in ("thinking", "redacted_thinking"):
            if hasattr(block, "model_dump"):
                thinking_blocks.append(block.model_dump(exclude_none=True))
            elif isinstance(block, dict):
                thinking_blocks.append(dict(block))
    return "\n".join(texts), tool_calls, thinking_blocks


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


class AnthropicProvider:
    """Anthropic 适配器：绝不传 temperature/top_p/top_k，原样保存 thinking blocks。"""

    name = "anthropic"

    def __init__(
        self,
        cfg: ProviderCfg,
        *,
        models: dict[str, ModelCfg] | None = None,
        api_key: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.cfg = cfg
        self.models = models or {}
        key = api_key if api_key is not None else os.environ.get(cfg.api_key_env or "ANTHROPIC_API_KEY", "")
        if http_client is None:
            trust_env = cfg.proxy == "env"
            http_client = httpx2.AsyncClient(trust_env=trust_env, timeout=cfg.timeout_s)
        self.client = anthropic.AsyncAnthropic(
            api_key=key or "missing-key",
            http_client=http_client,
            max_retries=0,
        )

    def _features(self, model_id: str) -> set[str]:
        mcfg = self.models.get(model_id)
        return set(mcfg.features) if mcfg is not None else set()

    async def chat(self, req: ChatRequest) -> ChatResponse:  # noqa: PLR0912, PLR0915
        system_txt, msgs = to_anthropic_messages(req.messages)
        kw: dict[str, Any] = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "messages": msgs,
            "timeout": req.timeout_s,
        }
        if system_txt:
            kw["system"] = system_txt

        feats = self._features(req.model)
        output_config: dict[str, Any] = {}
        if "adaptive_thinking" in feats:
            kw["thinking"] = {"type": "adaptive"} if req.thinking.enabled else {"type": "disabled"}
            if req.thinking.enabled:
                output_config["effort"] = req.thinking.effort
        elif "budget_thinking" in feats and req.thinking.enabled:
            raw_budget = {"low": 2048, "high": 8192, "max": 16000}[req.thinking.effort]
            kw["thinking"] = {
                "type": "enabled",
                "budget_tokens": min(raw_budget, max(1024, req.max_tokens - 1024)),
            }

        # 绝不发送 temperature / top_p / top_k（llm-router.md §12.2）
        if req.tools:
            kw["tools"] = [
                {
                    "name": t.wire_name,
                    "description": t.description,
                    "input_schema": to_strict_schema(t.input_schema),
                    "strict": True,
                }
                for t in req.tools
            ]
            kw["tool_choice"] = {"type": req.tool_choice}

        if output_config:
            kw["output_config"] = output_config

        t0 = time.perf_counter()
        parsed_dict: dict[str, Any] | None = None
        try:
            if req.mode == "native" and req.schema_model is not None and not req.tools:
                r = await self.client.messages.parse(**kw, output_format=req.schema_model)
                po = getattr(r, "parsed_output", None)
                if po is not None and getattr(r, "stop_reason", None) not in ("refusal", "max_tokens"):
                    parsed_dict = po.model_dump()
            else:
                r = await self.client.messages.create(**kw)
        except anthropic.RateLimitError as exc:
            raise ProviderRateLimited(str(exc), retry_after=_extract_retry_after(exc)) from exc
        except anthropic.APITimeoutError as exc:
            raise ProviderTimeout(str(exc)) from exc
        except anthropic.AuthenticationError as exc:
            raise ProviderBadRequest(str(exc), status_code=401) from exc
        except anthropic.PermissionDeniedError as exc:
            raise ProviderBadRequest(str(exc), status_code=403) from exc
        except anthropic.BadRequestError as exc:
            raise ProviderBadRequest(str(exc), status_code=400) from exc
        except anthropic.UnprocessableEntityError as exc:
            raise ProviderBadRequest(str(exc), status_code=422) from exc
        except anthropic.InternalServerError as exc:
            raise ProviderServerError(str(exc), status_code=getattr(exc, "status_code", 500) or 500) from exc
        except anthropic.APIStatusError as exc:
            code = int(getattr(exc, "status_code", 500) or 500)
            if code >= 500:
                raise ProviderServerError(str(exc), status_code=code) from exc
            raise ProviderBadRequest(str(exc), status_code=code) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderTimeout(str(exc)) from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        text, tool_calls, thinking_blocks = _extract_blocks(getattr(r, "content", None))
        reasoning = (
            ReasoningTrace(provider="anthropic", model=req.model, blocks=thinking_blocks) if thinking_blocks else None
        )
        return ChatResponse(
            content=text or None,
            tool_calls=tool_calls,
            reasoning=reasoning,
            finish_reason=norm_anthropic_stop_reason(getattr(r, "stop_reason", None)),
            usage=_usage_anthropic(getattr(r, "usage", None)),
            model_version=getattr(r, "model", None),
            request_id=getattr(r, "id", None),
            latency_ms=latency_ms,
            parsed=parsed_dict,
        )

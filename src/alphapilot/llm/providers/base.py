"""Provider Protocol、跨厂商消息转换与宽松 JSON 解析（llm-router.md §5 & §7）。"""

from __future__ import annotations

import json
import re
from typing import Any, Protocol

from alphapilot.llm.strict import to_strict_schema
from alphapilot.llm.types import ChatRequest, ChatResponse, FinishReason, LLMToolSpec, Message, ToolCall

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_THINK_TAG_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)


class Provider(Protocol):
    """单次 HTTP 调用适配器接口：不重试、不回退，错误归一化为 Provider*Error。"""

    name: str

    async def chat(self, req: ChatRequest) -> ChatResponse: ...


def to_openai_messages(messages: list[Message], *, include_reasoning: bool) -> list[dict[str, Any]]:
    """将统一 Message 列表转换为 OpenAI/DeepSeek 兼容格式。

    DeepSeek 规则：thinking 模式下带 tools 时，之前所有 assistant 消息必须完整回传 reasoning_content。
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "system":
            out.append({"role": "system", "content": m.content or ""})
        elif m.role == "user":
            out.append({"role": "user", "content": m.content or ""})
        elif m.role == "assistant":
            d: dict[str, Any] = {"role": "assistant", "content": m.content or ""}
            if m.tool_calls:
                d["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True),
                        },
                    }
                    for tc in m.tool_calls
                ]
            if include_reasoning:
                if m.reasoning is None or m.reasoning.provider != "deepseek" or m.reasoning.text is None:
                    raise AssertionError("调用前应当已经折叠过对话：缺少同源 DeepSeek reasoning_content")
                d["reasoning_content"] = m.reasoning.text
            out.append(d)
        elif m.role == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": m.tool_call_id or "",
                    "content": m.content or "",
                }
            )
    return out


def to_openai_tool(tool: LLMToolSpec, *, strict: bool) -> dict[str, Any]:
    params = to_strict_schema(tool.input_schema) if strict else tool.input_schema
    fn: dict[str, Any] = {
        "name": tool.wire_name,
        "description": tool.description,
        "parameters": params,
    }
    if strict:
        fn["strict"] = True
    return {"type": "function", "function": fn}


def to_anthropic_messages(messages: list[Message]) -> tuple[str, list[dict[str, Any]]]:
    """将统一 Message 列表转换为 Anthropic (system, messages) 格式，并合并连续 tool 消息。"""
    sys_parts: list[str] = []
    out: list[dict[str, Any]] = []

    i = 0
    while i < len(messages):
        m = messages[i]
        if m.role == "system":
            if m.content:
                sys_parts.append(m.content)
            i += 1
        elif m.role == "user":
            out.append({"role": "user", "content": [{"type": "text", "text": m.content or ""}]})
            i += 1
        elif m.role == "assistant":
            blocks: list[dict[str, Any]] = []
            if m.reasoning and m.reasoning.provider == "anthropic" and m.reasoning.blocks:
                blocks.extend(m.reasoning.blocks)
            if m.content:
                blocks.append({"type": "text", "text": m.content})
            if m.tool_calls:
                blocks.extend(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments} for tc in m.tool_calls
                )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            out.append({"role": "assistant", "content": blocks})
            i += 1
        elif m.role == "tool":
            # 连续的 tool 结果合并进同一条 user 消息
            result_blocks: list[dict[str, Any]] = []
            while i < len(messages) and messages[i].role == "tool":
                tm = messages[i]
                result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tm.tool_call_id or "",
                        "content": tm.content or "",
                        "is_error": tm.is_error,
                    }
                )
                i += 1
            out.append({"role": "user", "content": result_blocks})
        else:
            i += 1

    return "\n\n".join(sys_parts), out


def parse_openai_tool_calls(raw_calls: Any) -> list[ToolCall]:
    if not raw_calls:
        return []
    out: list[ToolCall] = []
    for item in raw_calls:
        fn = getattr(item, "function", None)
        if fn is None:
            continue
        raw_args = getattr(fn, "arguments", "{}") or "{}"
        try:
            parsed = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            if not isinstance(parsed, dict):
                parsed = {}
        except json.JSONDecodeError:
            parsed = {}
        out.append(ToolCall(id=str(getattr(item, "id", "")), name=str(getattr(fn, "name", "")), arguments=parsed))
    return out


def norm_openai_finish_reason(raw: str | None) -> FinishReason:
    mapping: dict[str, FinishReason] = {
        "stop": "stop",
        "length": "length",
        "tool_calls": "tool_calls",
        "content_filter": "content_filter",
        "refusal": "refusal",
    }
    return mapping.get(raw or "stop", "other")


def norm_anthropic_stop_reason(raw: str | None) -> FinishReason:
    mapping: dict[str, FinishReason] = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
        "refusal": "refusal",
    }
    return mapping.get(raw or "end_turn", "other")


def strip_think_tags(text: str) -> tuple[str, str | None]:
    """剥离 Ollama/Qwen 输出中的 <think>...</think>，返回 (正文, 思考文本)。"""
    thoughts: list[str] = []

    def _collect(m: re.Match[str]) -> str:
        thoughts.append(m.group(1).strip())
        return ""

    cleaned = _THINK_TAG_RE.sub(_collect, text).strip()
    return cleaned, ("\n".join(thoughts) if thoughts else None)


def parse_json_lenient(text: str | None) -> dict[str, Any] | None:
    """宽松提取首个合法 JSON 对象（去掉代码围栏与前后缀说明文字）。"""
    if not text or not text.strip():
        return None
    candidate = text.strip()
    fence = _CODE_FENCE_RE.search(candidate)
    if fence:
        candidate = fence.group(1).strip()

    try:
        loaded = json.loads(candidate)
        return loaded if isinstance(loaded, dict) else None
    except json.JSONDecodeError:
        pass

    # 尝试扫描首个 '{' 并使用 raw_decode 解析
    decoder = json.JSONDecoder()
    idx = candidate.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(candidate, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = candidate.find("{", idx + 1)
    return None

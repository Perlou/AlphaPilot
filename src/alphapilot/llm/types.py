"""LLM Router 统一消息、工具定义与响应模型（llm-router.md §3）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ReasoningTrace(BaseModel):
    """按 provider 与 model 标记的推理链，用于安全回传与跨模型折叠检测。"""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["deepseek", "anthropic", "ollama", "fake"]
    model: str
    text: str | None = None
    blocks: list[dict[str, Any]] | None = None


class ToolCall(BaseModel):
    """模型发起的单个工具调用（name 为 wire 名，如 data_describe）。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    """跨 provider 统一的对话消息结构。"""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None
    reasoning: ReasoningTrace | None = None
    is_error: bool = False


class LLMToolSpec(BaseModel):
    """供 LLM tool calling 使用的工具描述（与 tools.ToolSpec 解耦，满足 L0 分层）。"""

    model_config = ConfigDict(extra="forbid")

    wire_name: str
    description: str
    input_schema: dict[str, Any]

    @property
    def fingerprint(self) -> str:
        raw = json.dumps(
            {
                "wire_name": self.wire_name,
                "description": self.description,
                "input_schema": self.input_schema,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


class ThinkingCfg(BaseModel):
    """推理模式配置（medium/xhigh 在加载配置时归一化为 high）。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    effort: Literal["low", "high", "max"] = "high"


class Usage(BaseModel):
    """归一化 token 用量（output 已含 reasoning，计费不重复计算）。"""

    model_config = ConfigDict(extra="forbid")

    input_cache_hit: int = 0
    input_cache_miss: int = 0
    output: int = 0
    reasoning: int = 0
    cache_write: int = 0


FinishReason = Literal["stop", "length", "tool_calls", "refusal", "content_filter", "other"]
StructuredMode = Literal["text", "json_object", "strict_tool", "native"]


class ChatRequest(BaseModel):
    """传给单个 Provider.chat() 的单次 HTTP 请求参数。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    model: str
    messages: list[Message]
    tools: list[LLMToolSpec] = Field(default_factory=list)
    tool_choice: Literal["auto", "none"] = "auto"
    mode: StructuredMode = "text"
    schema_model: type[BaseModel] | None = None
    thinking: ThinkingCfg = Field(default_factory=ThinkingCfg)
    temperature: float | None = None
    max_tokens: int = 4096
    timeout_s: float = 180.0
    # 以下元信息仅供 FakeProvider 匹配脚本，不发送至真实模型且不进入缓存键
    role: str = ""
    step: int = 0
    attempt: int = 0
    provider_hint: str = ""
    hid: int | None = None


class ChatResponse(BaseModel):
    """单个 Provider.chat() 的归一化返回。"""

    model_config = ConfigDict(extra="forbid")

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    reasoning: ReasoningTrace | None = None
    finish_reason: FinishReason = "stop"
    usage: Usage = Field(default_factory=Usage)
    model_version: str | None = None
    request_id: str | None = None
    latency_ms: int = 0
    parsed: dict[str, Any] | None = None


@dataclass(frozen=True)
class ModelRef:
    """`provider:model` 模型引用。"""

    provider: str
    model: str

    @classmethod
    def parse(cls, raw: str) -> ModelRef:
        if ":" not in raw:
            raise ValueError(f"模型引用必须为 provider:model 格式，收到：{raw!r}")
        provider, model = raw.split(":", 1)
        return cls(provider=provider.strip(), model=model.strip())

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass
class CallCtx:
    """单次逻辑 LLM 调用的上下文。"""

    run_id: str | None
    node: str
    role: str
    step: int = 0
    prompt_version: str = "v1"
    reserve_pool: Literal["normal", "report"] = "normal"
    llm_overrides: dict[str, str] = field(default_factory=dict)
    hid: int | None = None

    def with_step(self, step: int) -> CallCtx:
        return CallCtx(
            run_id=self.run_id,
            node=self.node,
            role=self.role,
            step=step,
            prompt_version=self.prompt_version,
            reserve_pool=self.reserve_pool,
            llm_overrides=dict(self.llm_overrides),
            hid=self.hid,
        )


@dataclass
class CallMeta:
    """单次逻辑调用的审计与计费元信息。"""

    logical_call_id: str
    provider: str
    model: str
    mode: str
    attempts: int
    cache_hit: bool
    cost_usd: float
    latency_ms: int
    fallback_from: list[str]
    usage: Usage
    model_version: str | None = None


@dataclass
class ToolLoopResult[T: BaseModel]:
    """run_tool_loop 的执行结果。"""

    final: T
    transcript: list[Message]
    tool_calls_used: int
    metas: list[CallMeta]

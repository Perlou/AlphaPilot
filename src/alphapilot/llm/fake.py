"""FakeLLM 脚本化 Provider（故障注入、DeepSeek 协议回归与请求录制，llm-router.md §11）。"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from alphapilot.llm.errors import (
    FakeScriptError,
    ProviderBadRequest,
    ProviderRateLimited,
    ProviderServerError,
    ProviderTimeout,
    SimulatedCrash,
)
from alphapilot.llm.strict import submit_tool_name
from alphapilot.llm.types import ChatRequest, ChatResponse, ReasoningTrace, ToolCall, Usage


@dataclass
class RecordedRequest:
    provider: str
    role: str
    step: int
    attempt: int
    request: ChatRequest


@dataclass
class _ScriptEntry:
    match: dict[str, Any]
    spec: dict[str, Any]
    consumed: int = 0
    crashed_once: bool = False


class FakeScript:
    """加载并管理 FakeLLM 脚本（同时兼容 `steps:` 与按角色分段的 YAML 格式）。"""

    def __init__(
        self,
        data: dict[str, Any],
        *,
        base_dir: Path | None = None,
    ) -> None:
        self.raw = copy.deepcopy(data)
        self.base_dir = base_dir
        meta = data.get("meta", {}) if isinstance(data.get("meta"), dict) else {}
        self.name: str = str(data.get("name") or meta.get("name") or "inline")
        self.panel: str = str(meta.get("panel") or data.get("panel") or "planted_lowvol_tiny")
        self.strict: bool = bool(data.get("strict", True))
        self.sim: str | None = data.get("sim") or meta.get("sim")
        raw_cutoff = data.get("knowledge_cutoff") or meta.get("knowledge_cutoff")
        self.knowledge_cutoff: date | None = date.fromisoformat(str(raw_cutoff)) if raw_cutoff is not None else None
        defaults = data.get("defaults", {}) if isinstance(data.get("defaults"), dict) else {}
        raw_usage = defaults.get("usage", {}) if isinstance(defaults.get("usage"), dict) else {}
        self.default_usage = Usage(
            input_cache_hit=int(raw_usage.get("cache_hit", 0)),
            input_cache_miss=int(raw_usage.get("input", 1000)),
            output=int(raw_usage.get("output", 300)),
            reasoning=int(raw_usage.get("reasoning", 0)),
        )
        self.default_latency_ms: int = int(defaults.get("latency_ms", 2))

        self.entries: list[_ScriptEntry] = []
        self._role_queues: dict[tuple[str | None, str], list[_ScriptEntry]] = {}
        self._parse_entries(data)

    @classmethod
    def from_yaml(cls, path: Path) -> FakeScript:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(data, base_dir=path.parent)

    def _parse_entries(self, data: dict[str, Any]) -> None:  # noqa: PLR0912
        # 格式 A（llm-router.md §11）：steps 列表，每条带 match
        if isinstance(data.get("steps"), list):
            for item in data["steps"]:
                if isinstance(item, dict):
                    match = dict(item.get("match", {}))
                    spec = {k: v for k, v in item.items() if k != "match"}
                    self.entries.append(_ScriptEntry(match=match, spec=spec))

        # 格式 B（testing-and-evals.md §5.2）：顶层按 role 分段，providers 下按 provider/role 分段
        for role in ("planner", "coder", "critic", "reporter", "monitor"):
            items = data.get(role)
            if isinstance(items, list):
                q = self._role_queues.setdefault((None, role), [])
                for item in items:
                    if isinstance(item, dict):
                        q.append(_ScriptEntry(match={"role": role}, spec=dict(item)))

        prov_map = data.get("providers")
        if isinstance(prov_map, dict):
            for pname, role_map in prov_map.items():
                if not isinstance(role_map, dict):
                    continue
                for role, items in role_map.items():
                    if isinstance(items, list):
                        q = self._role_queues.setdefault((str(pname), str(role)), [])
                        for item in items:
                            if isinstance(item, dict):
                                q.append(
                                    _ScriptEntry(match={"provider": str(pname), "role": str(role)}, spec=dict(item))
                                )

    def next_entry(self, *, provider: str, req: ChatRequest) -> _ScriptEntry | None:
        # 1. 优先匹配 provider 专属队列
        pq = self._role_queues.get((provider, req.role))
        if pq:
            for e in pq:
                if e.consumed == 0:
                    return e

        # 2. 匹配 steps 列表（按顺序第一条匹配）
        for e in self.entries:
            m = e.match
            if "role" in m and m["role"] not in ("*", req.role):
                continue
            if "provider" in m and m["provider"] not in ("*", provider):
                continue
            if "step" in m and m["step"] not in ("*", req.step):
                continue
            if "attempt" in m and m["attempt"] not in ("*", req.attempt):
                continue
            if "hid" in m and m["hid"] not in ("*", req.hid):
                continue
            return e

        # 3. 匹配通用角色顺序队列（testing-and-evals.md §5.2）
        gq = self._role_queues.get((None, req.role))
        if gq:
            for e in gq:
                if e.consumed == 0:
                    return e

        return None

    def unconsumed_entries(self) -> list[_ScriptEntry]:
        out: list[_ScriptEntry] = []
        for q in self._role_queues.values():
            out.extend(e for e in q if e.consumed == 0)
        return out


@dataclass
class FakeProvider:
    """可注入故障、可做 DeepSeek 协议校验与请求录制的脚本化 Provider。"""

    script: FakeScript
    name: str = "fake"
    sim: str | None = None
    requests: list[RecordedRequest] = field(default_factory=list)
    _call_seq: int = 0

    def __post_init__(self) -> None:
        if self.sim is None and self.script.sim is not None:
            self.sim = self.script.sim

    def _check_deepseek_sim(self, req: ChatRequest) -> None:
        """sim='deepseek'：模拟 DeepSeek 协议约束——thinking+tools 时缺失 reasoning_content 抛 400。"""
        if self.sim != "deepseek":
            return
        if not (req.thinking.enabled and req.tools):
            return
        for m in req.messages:
            if m.role == "assistant" and (m.reasoning is None or m.reasoning.text is None):
                raise ProviderBadRequest(
                    "DeepSeek 协议错误：thinking 模式下带 tools 必须回传历史 assistant 的 reasoning_content",
                    status_code=400,
                )

    def _load_json_file(self, rel_path: str) -> Any:
        p = Path(rel_path)
        if not p.is_absolute() and self.script.base_dir is not None:
            p = self.script.base_dir / p
        return json.loads(p.read_text(encoding="utf-8"))

    async def chat(self, req: ChatRequest) -> ChatResponse:  # noqa: PLR0911, PLR0912, PLR0915
        self._call_seq += 1
        self.requests.append(
            RecordedRequest(
                provider=self.name,
                role=req.role,
                step=req.step,
                attempt=req.attempt,
                request=req,
            )
        )
        self._check_deepseek_sim(req)

        entry = self.script.next_entry(provider=self.name, req=req)
        if entry is None:
            raise FakeScriptError(
                f"FakeLLM 脚本无匹配项：provider={self.name} role={req.role} step={req.step} attempt={req.attempt}"
            )

        spec = entry.spec

        # 模拟进程崩溃：第一次抛 SimulatedCrash，不标记 consumed；恢复重跑后消费 `then`
        if spec.get("crash_once") and not entry.crashed_once:
            entry.crashed_once = True
            raise SimulatedCrash(f"SimulatedCrash at {self.name}/{req.role}/step={req.step}")
        if spec.get("crash_once") and entry.crashed_once and isinstance(spec.get("then"), dict):
            spec = spec["then"]

        entry.consumed += 1

        # 1. 错误故障注入
        err = spec.get("error") or spec.get("fault")
        if err in ("rate_limit", "rate_limited"):
            raise ProviderRateLimited("fake 429 rate limit", retry_after=float(spec.get("retry_after", 0.0)))
        if err in ("server_500", "server_error"):
            raise ProviderServerError("fake 503 server error", status_code=int(spec.get("status_code", 503)))
        if err == "timeout":
            raise ProviderTimeout("fake timeout")
        if err == "bad_request":
            raise ProviderBadRequest("fake 400 bad request", status_code=400)

        usage = self.script.default_usage
        if isinstance(spec.get("usage"), dict):
            u = spec["usage"]
            usage = Usage(
                input_cache_hit=int(u.get("cache_hit", 0)),
                input_cache_miss=int(u.get("input", 1000)),
                output=int(u.get("output", 300)),
                reasoning=int(u.get("reasoning", 0)),
            )

        reasoning_provider: Any = self.name if self.name in ("deepseek", "anthropic", "ollama", "fake") else "fake"
        reasoning_text = spec.get("reasoning")
        if reasoning_text is None and req.thinking.enabled:
            reasoning_text = f"fake reasoning for {req.role} step {req.step}"
        reasoning = (
            ReasoningTrace(
                provider=reasoning_provider,
                model=req.model,
                text=str(reasoning_text) if reasoning_text is not None else None,
            )
            if (reasoning_text is not None or req.thinking.enabled)
            else None
        )

        # 2. 拒答 / 空白 / length 截断 / 原始文本
        if spec.get("refusal") or err == "refusal":
            return ChatResponse(
                content="我无法满足该请求。",
                finish_reason="refusal",
                usage=usage,
                reasoning=reasoning,
                model_version=req.model,
                request_id=f"fake_{self._call_seq}",
                latency_ms=self.script.default_latency_ms,
            )

        if spec.get("blank") or err == "empty_json":
            return ChatResponse(
                content="   \n",
                finish_reason="stop",
                usage=usage,
                reasoning=reasoning,
                model_version=req.model,
                request_id=f"fake_{self._call_seq}",
                latency_ms=self.script.default_latency_ms,
            )

        if err == "length":
            return ChatResponse(
                content=str(spec.get("raw") or '{"partial": '),
                finish_reason="length",
                usage=usage,
                reasoning=reasoning,
                model_version=req.model,
                request_id=f"fake_{self._call_seq}",
                latency_ms=self.script.default_latency_ms,
            )

        if "raw" in spec:
            return ChatResponse(
                content=str(spec["raw"]),
                finish_reason="stop",
                usage=usage,
                reasoning=reasoning,
                model_version=req.model,
                request_id=f"fake_{self._call_seq}",
                latency_ms=self.script.default_latency_ms,
            )

        # 3. tool_calls（ReAct 轮）
        if "tool_calls" in spec:
            calls: list[ToolCall] = []
            for idx, tc in enumerate(spec["tool_calls"]):
                args = tc.get("arguments") if "arguments" in tc else tc.get("args", {})
                calls.append(
                    ToolCall(
                        id=str(tc.get("id") or f"call_{self._call_seq}_{idx}"),
                        name=str(tc["name"]),
                        arguments=dict(args) if isinstance(args, dict) else {},
                    )
                )
            return ChatResponse(
                content=spec.get("content"),
                tool_calls=calls,
                reasoning=reasoning,
                finish_reason="tool_calls",
                usage=usage,
                model_version=req.model,
                request_id=f"fake_{self._call_seq}",
                latency_ms=self.script.default_latency_ms,
            )

        # 4. submit / final（ReAct 交卷）
        if "submit" in spec or "final" in spec:
            payload = spec["submit"] if "submit" in spec else spec["final"]
            sname = submit_tool_name(req.schema_model) if req.schema_model is not None else "submit"
            return ChatResponse(
                content=None,
                tool_calls=[
                    ToolCall(
                        id=f"submit_{self._call_seq}",
                        name=sname,
                        arguments=dict(payload) if isinstance(payload, dict) else {},
                    )
                ],
                reasoning=reasoning,
                finish_reason="tool_calls",
                usage=usage,
                model_version=req.model,
                request_id=f"fake_{self._call_seq}",
                latency_ms=self.script.default_latency_ms,
            )

        # 5. 结构化对象（output / json / output_file / json_file）
        obj: Any = None
        if "output" in spec:
            obj = spec["output"]
        elif "json" in spec:
            obj = spec["json"]
        elif "output_file" in spec:
            obj = self._load_json_file(str(spec["output_file"]))
        elif "json_file" in spec:
            obj = self._load_json_file(str(spec["json_file"]))

        if obj is not None:
            if req.mode == "strict_tool" and req.schema_model is not None:
                sname = submit_tool_name(req.schema_model)
                return ChatResponse(
                    content=None,
                    tool_calls=[ToolCall(id=f"submit_{self._call_seq}", name=sname, arguments=dict(obj))],
                    reasoning=reasoning,
                    finish_reason="tool_calls",
                    usage=usage,
                    model_version=req.model,
                    request_id=f"fake_{self._call_seq}",
                    latency_ms=self.script.default_latency_ms,
                )
            return ChatResponse(
                content=json.dumps(obj, ensure_ascii=False),
                parsed=dict(obj) if (req.mode == "native" and isinstance(obj, dict)) else None,
                reasoning=reasoning,
                finish_reason="stop",
                usage=usage,
                model_version=req.model,
                request_id=f"fake_{self._call_seq}",
                latency_ms=self.script.default_latency_ms,
            )

        # 6. 纯文本 content
        return ChatResponse(
            content=str(spec.get("content", "")),
            reasoning=reasoning,
            finish_reason="stop",
            usage=usage,
            model_version=req.model,
            request_id=f"fake_{self._call_seq}",
            latency_ms=self.script.default_latency_ms,
        )

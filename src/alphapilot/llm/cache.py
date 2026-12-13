"""LLM 结果缓存（sha256 稳定键、zstd 文件缓存与 readonly 回放，llm-router.md §8）。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import zstandard as zstd
from pydantic import BaseModel, ConfigDict, Field

from alphapilot.llm.types import ChatRequest, ChatResponse, Message, ModelRef, Usage


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def schema_fingerprint(schema_model: type[BaseModel] | None) -> str | None:
    if schema_model is None:
        return None
    raw = _canonical_json(schema_model.model_json_schema()).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_message(m: Message) -> dict[str, Any]:
    out: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        out["tool_calls"] = [{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in m.tool_calls]
    if m.tool_call_id is not None:
        out["tool_call_id"] = m.tool_call_id
    if m.reasoning is not None:
        out["reasoning"] = m.reasoning.model_dump()
    return out


def cache_key(ref: ModelRef, req: ChatRequest, prompt_version: str) -> str:
    """计算字节级稳定的结果缓存键（不含 run_id、时间戳、密钥或重试计数）。"""
    payload = {
        "v": 2,
        "provider": ref.provider,
        "model": ref.model,
        "endpoint": "beta" if req.mode == "strict_tool" else "default",
        "messages": [_normalize_message(m) for m in req.messages],
        "schema": schema_fingerprint(req.schema_model),
        "params": {
            "mode": req.mode,
            "thinking": req.thinking.model_dump(),
            "max_tokens": req.max_tokens,
            "temperature": None if req.thinking.enabled else req.temperature,
            "tools": [t.fingerprint for t in sorted(req.tools, key=lambda t: t.wire_name)],
            "tool_choice": req.tool_choice,
        },
        "prompt_version": prompt_version,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def prompt_digest(messages: list[Message]) -> str:
    """生成用于 llm 事件日志的 16 位 prompt 摘要（不记录正文）。"""
    raw = _canonical_json([_normalize_message(m) for m in messages]).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


class CacheEntry(BaseModel):
    """单条缓存值（成功校验后的结果与原始用量）。"""

    model_config = ConfigDict(extra="forbid")

    key: str
    provider: str
    model: str
    role: str
    prompt_version: str
    response: ChatResponse
    parsed_json: dict[str, Any] | None = None
    usage: Usage = Field(default_factory=Usage)
    orig_cost_usd: float = 0.0
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class CacheBackend(Protocol):
    def get(self, key: str) -> CacheEntry | None: ...

    def put(self, entry: CacheEntry) -> None: ...


class InMemoryCacheBackend:
    """内存版缓存（单测专用）。"""

    def __init__(self) -> None:
        self._items: dict[str, CacheEntry] = {}

    def get(self, key: str) -> CacheEntry | None:
        return self._items.get(key)

    def put(self, entry: CacheEntry) -> None:
        self._items[entry.key] = entry


class FileCacheBackend:
    """磁盘 zstd 压缩文件缓存：`<root>/<key[:2]>/<key>.json.zst`。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cctx = zstd.ZstdCompressor(level=3)
        self._dctx = zstd.ZstdDecompressor()

    def _path(self, key: str) -> Path:
        return self.root / key[:2] / f"{key}.json.zst"

    def get(self, key: str) -> CacheEntry | None:
        path = self._path(key)
        if not path.exists():
            return None
        raw = self._dctx.decompress(path.read_bytes())
        return CacheEntry.model_validate_json(raw)

    def put(self, entry: CacheEntry) -> None:
        path = self._path(entry.key)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = entry.model_dump_json().encode("utf-8")
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(self._cctx.compress(payload))
        tmp.replace(path)


class LLMCache:
    """支持 readwrite / readonly / off 三模式的结果缓存门面。"""

    def __init__(
        self,
        *,
        mode: Literal["readwrite", "readonly", "off"] = "readwrite",
        backend: CacheBackend | None = None,
    ) -> None:
        self.mode = mode
        self.backend: CacheBackend = backend if backend is not None else InMemoryCacheBackend()

    def get(self, key: str) -> CacheEntry | None:
        if self.mode == "off":
            return None
        return self.backend.get(key)

    def put(self, entry: CacheEntry) -> None:
        if self.mode != "readwrite":
            return
        self.backend.put(entry)

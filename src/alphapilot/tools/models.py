"""工具模型、规范定义与注册表（tools-and-mcp.md §2.3、§6）。"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from alphapilot.tools.context import BudgetView, ToolContext

ToolProfile = Literal["research", "ops", "internal"]
WIRE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
CANONICAL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")


def canonical_to_wire(name: str) -> str:
    """规范名 `<domain>.<verb>` 转 wire 名 `<domain>_<verb>`（tools-and-mcp.md §6）。"""
    wire = name.replace(".", "_")
    if not WIRE_NAME_RE.fullmatch(wire):
        raise ValueError(f"工具 wire 名不合法：{wire!r}（来源 {name!r}）")
    return wire


class ToolErrorInfo(BaseModel):
    """结构化工具错误信息（不含敏感数据）。"""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class ToolMeta(BaseModel):
    """工具调用元信息。"""

    model_config = ConfigDict(extra="forbid")

    tool: str
    duration_ms: int = 0
    counted_trial: bool = False
    truncated: bool = False
    redactions: int = 0
    budget_after: dict[str, Any] | None = None


class ToolResult(BaseModel):
    """所有工具的统一返回信封。"""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    data: dict[str, Any] | None = None
    error: ToolErrorInfo | None = None
    warnings: list[str] = Field(default_factory=list)
    trial_id: int | None = None
    meta: ToolMeta


@dataclass(frozen=True)
class ToolAnnotationsSpec:
    """不依赖 MCP SDK 的工具注解（mcp 层转换为 mcp.types.ToolAnnotations）。"""

    read_only_hint: bool = True
    destructive_hint: bool = False
    idempotent_hint: bool = True
    open_world_hint: bool = False


class Guard(Protocol):
    """护栏钩子协议：before 在工具执行前校验，after 在成功脱敏后校验。"""

    def before(self, ctx: ToolContext, spec: ToolSpec, params: BaseModel) -> None: ...

    def after(self, ctx: ToolContext, spec: ToolSpec, result: ToolResult) -> None: ...


ToolFn = Callable[..., ToolResult]


@dataclass(frozen=True)
class ToolSpec:
    """单个工具的完整声明（schema、profile、护栏、超时与注解）。"""

    name: str
    wire_name: str
    description: str
    profiles: frozenset[ToolProfile]
    counts_trial: bool
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    fn: ToolFn
    guards: tuple[Guard, ...] = ()
    timeout_s: float = 10.0
    max_items: int | None = 100
    annotations: ToolAnnotationsSpec = field(default_factory=ToolAnnotationsSpec)
    free_text_fields: frozenset[str] = frozenset()
    internal_input_model: type[BaseModel] | None = None

    def input_model_for(self, profile: ToolProfile) -> type[BaseModel]:
        """同一工具在 internal profile 下允许更宽的输入模型（如 backtest.run 的 HOLDOUT 参数）。"""
        if profile == "internal" and self.internal_input_model is not None:
            return self.internal_input_model
        return self.input_model


class ToolRegistry:
    """工具注册表：显式维护 canonical ↔ wire 唯一映射并按 profile 过滤。"""

    def __init__(self) -> None:
        self._by_canonical: dict[str, ToolSpec] = {}
        self._by_wire: dict[str, str] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        if not CANONICAL_NAME_RE.fullmatch(spec.name):
            raise ValueError(f"工具规范名必须为 <domain>.<verb>：{spec.name!r}")
        if not WIRE_NAME_RE.fullmatch(spec.wire_name):
            raise ValueError(f"工具 wire 名不合法：{spec.wire_name!r}")
        if spec.name in self._by_canonical:
            raise ValueError(f"重复注册工具：{spec.name!r}")
        if spec.wire_name in self._by_wire:
            other = self._by_wire[spec.wire_name]
            raise ValueError(f"wire 名冲突：{spec.wire_name!r} 同时映射到 {other!r} 与 {spec.name!r}")
        self._by_canonical[spec.name] = spec
        self._by_wire[spec.wire_name] = spec.name
        return spec

    def resolve(self, name: str) -> ToolSpec:
        if name in self._by_canonical:
            return self._by_canonical[name]
        canonical = self._by_wire.get(name)
        if canonical is not None:
            return self._by_canonical[canonical]
        raise KeyError(f"未知工具：{name!r}")

    def list_tools(self, profile: ToolProfile) -> list[ToolSpec]:
        return [spec for spec in self._by_canonical.values() if profile in spec.profiles]

    def all_specs(self) -> list[ToolSpec]:
        return list(self._by_canonical.values())

    def wire_map(self) -> dict[str, str]:
        return dict(self._by_wire)


def make_budget_dict(budget: BudgetView) -> dict[str, Any]:
    return {
        "trials_max": budget.trials_max,
        "trials_used": budget.trials_used,
        "llm_usd_max": budget.llm_usd_max,
        "llm_usd_used": budget.llm_usd_used,
    }

"""默认工具目录装配（12 research + 7 ops + 4 internal，含 M8 另类与 PIT-RAG 工具）。"""

from __future__ import annotations

from alphapilot.tools.alt import build_alt_tool_specs
from alphapilot.tools.internal import build_internal_tool_specs
from alphapilot.tools.models import ToolRegistry
from alphapilot.tools.ops import build_ops_tool_specs
from alphapilot.tools.registry_tools import build_registry_tool_specs
from alphapilot.tools.research import build_research_tool_specs


def build_default_registry() -> ToolRegistry:
    """构建完整默认工具注册表：research=12、ops=7、internal=4。"""
    reg = ToolRegistry()
    for spec in (
        *build_research_tool_specs(),
        *build_registry_tool_specs(),
        *build_ops_tool_specs(),
        *build_alt_tool_specs(),
        *build_internal_tool_specs(),
    ):
        reg.register(spec)
    return reg

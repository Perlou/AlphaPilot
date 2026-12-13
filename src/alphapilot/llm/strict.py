"""JSON Schema strict 转换与 submit_<schema> 工具构造（llm-router.md §5.1）。"""

from __future__ import annotations

import copy
import re
from typing import Any

from pydantic import BaseModel

from alphapilot.llm.types import LLMToolSpec

_STRIPPED_CONSTRAINTS = (
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "pattern",
    "format",
    "default",
    "minItems",
    "maxItems",
    "title",
)


def _camel_to_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def submit_tool_name(schema_model: type[BaseModel]) -> str:
    """构造 strict_tool / ReAct 交卷工具名（如 PlanOutput -> submit_plan_output）。"""
    return f"submit_{_camel_to_snake(schema_model.__name__)}"


def _resolve_refs(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        if "$ref" in node:
            ref_path = str(node["$ref"])
            ref_name = ref_path.rsplit("/", 1)[-1]
            target = copy.deepcopy(defs.get(ref_name, {}))
            merged = {k: v for k, v in node.items() if k != "$ref"}
            target.update(merged)
            return _resolve_refs(target, defs)
        return {k: _resolve_refs(v, defs) for k, v in node.items() if k != "$defs"}
    if isinstance(node, list):
        return [_resolve_refs(item, defs) for item in node]
    return node


def _strictify_node(node: Any) -> Any:  # noqa: PLR0912
    if not isinstance(node, dict):
        return node

    out: dict[str, Any] = {}
    notes: list[str] = []
    for k, v in node.items():
        if k in _STRIPPED_CONSTRAINTS:
            if k != "title":
                notes.append(f"{k}={v}")
            continue
        out[k] = v

    if notes:
        base_desc = str(out.get("description", "")).strip()
        extra = f"约束: {', '.join(notes)}"
        out["description"] = f"{base_desc}（{extra}）" if base_desc else extra

    if "anyOf" in out and isinstance(out["anyOf"], list):
        out["anyOf"] = [_strictify_node(sub) for sub in out["anyOf"]]

    if out.get("type") == "object" or "properties" in out:
        props = out.get("properties", {})
        if isinstance(props, dict):
            req_orig = set(out.get("required", []))
            new_props: dict[str, Any] = {}
            for pk, pv in props.items():
                spv = _strictify_node(pv)
                if pk not in req_orig:
                    # strict 模式要求所有属性均在 required 中，可选字段转为 anyOf: [T, null]
                    if isinstance(spv, dict) and "anyOf" in spv:
                        has_null = any(isinstance(x, dict) and x.get("type") == "null" for x in spv["anyOf"])
                        if not has_null:
                            spv = {**spv, "anyOf": [*spv["anyOf"], {"type": "null"}]}
                    elif isinstance(spv, dict) and spv.get("type") != "null":
                        desc = spv.pop("description", None)
                        wrapped: dict[str, Any] = {"anyOf": [spv, {"type": "null"}]}
                        if desc:
                            wrapped["description"] = desc
                        spv = wrapped
                new_props[pk] = spv
            out["type"] = "object"
            out["properties"] = new_props
            out["required"] = sorted(new_props.keys())
            out["additionalProperties"] = False

    if out.get("type") == "array" and "items" in out:
        out["items"] = _strictify_node(out["items"])

    return out


def to_strict_schema(schema_or_model: type[BaseModel] | dict[str, Any]) -> dict[str, Any]:
    """将 Pydantic 模型或 JSON Schema 转为 OpenAI/DeepSeek/Anthropic strict 兼容格式。"""
    raw = schema_or_model.model_json_schema() if isinstance(schema_or_model, type) else copy.deepcopy(schema_or_model)
    defs = raw.get("$defs", {}) if isinstance(raw, dict) else {}
    inlined = _resolve_refs(raw, defs if isinstance(defs, dict) else {})
    result = _strictify_node(inlined)
    return result if isinstance(result, dict) else {"type": "object", "properties": {}, "additionalProperties": False}


def build_submit_tool(schema_model: type[BaseModel]) -> LLMToolSpec:
    """为结构化输出构造对应的 submit_<schema> 工具定义。"""
    return LLMToolSpec(
        wire_name=submit_tool_name(schema_model),
        description=f"提交最终结构化输出（{schema_model.__name__}）。",
        input_schema=to_strict_schema(schema_model),
    )

"""Pydantic 输入模型到扁平函数签名的适配器（tools-and-mcp.md §5.2）。"""

from __future__ import annotations

import inspect
from typing import Annotated, Any

from pydantic import BaseModel
from pydantic_core import PydanticUndefined


def _field_annotation(field_info: Any) -> Any:
    """将 Pydantic FieldInfo 的类型注解与约束元数据组合为 Annotated（避免多包一层 params）。"""
    base_ann = field_info.annotation
    metadata = list(getattr(field_info, "metadata", ()))
    if not metadata and getattr(field_info, "description", None) is None:
        return base_ann
    # 把 FieldInfo 的校验约束与说明保留给 MCP SDK 生成 JSON Schema
    if metadata:
        # 含 Annotated 元数据（如 Field(discriminator=...) / Gt / MaxLen）直接展开
        items = [base_ann, *metadata]
        if field_info.description is not None:
            from pydantic import Field

            items.append(Field(description=field_info.description))
        ann_obj: Any = Annotated
        return ann_obj[tuple(items)]
    return Annotated[base_ann, field_info]


def signature_from_model(
    input_model: type[BaseModel],
    *,
    ctx_param: tuple[str, Any] | None = None,
    returns: Any = inspect.Signature.empty,
) -> tuple[inspect.Signature, dict[str, Any]]:
    """把 input_model 的每个字段展开为扁平关键字参数签名与注解字典。"""
    params: list[inspect.Parameter] = []
    annotations: dict[str, Any] = {}

    if ctx_param is not None:
        cname, ctype = ctx_param
        params.append(inspect.Parameter(cname, inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=ctype))
        annotations[cname] = ctype

    for fname, finfo in input_model.model_fields.items():
        ann = _field_annotation(finfo)
        if finfo.is_required():
            default: Any = inspect.Parameter.empty
        elif finfo.default is not PydanticUndefined:
            default = finfo.default
        elif finfo.default_factory is not None:
            default = finfo.default_factory()  # type: ignore[call-arg]
        else:
            default = None
        params.append(inspect.Parameter(fname, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=ann))
        annotations[fname] = ann

    if returns is not inspect.Signature.empty:
        annotations["return"] = returns

    return inspect.Signature(params, return_annotation=returns), annotations

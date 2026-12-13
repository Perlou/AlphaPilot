"""游标分页编码/解码工具（api.md §1.4）。"""

from __future__ import annotations

import base64
import json
from typing import Any

from alphapilot.services.errors import ValidationServiceError


def encode_cursor(payload: dict[str, Any]) -> str:
    """将游标字典编码为 URL 安全的无填充 base64 字符串。"""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> dict[str, Any]:
    """解码分页游标；格式非法时抛出 422。"""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("cursor must be object")
        return obj
    except Exception as exc:
        raise ValidationServiceError("无效的分页游标 cursor", error_type="invalid-cursor") from exc

"""structlog 配置（architecture.md §7.2）。

每个进程入口调用一次 configure_logging。日志一律写 stderr：stdout 留给命令输出（--json）和 MCP stdio 的 JSON-RPC。
标准库 logging 通过 ProcessorFormatter 统一成同样的格式。
"""

import logging
import sys
from collections.abc import Mapping
from typing import Any, TextIO

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from alphapilot.core.redaction import is_secret_key
from alphapilot.core.settings import Settings

REDACTED = "***"


def _redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


def _redact(mapping: Mapping[Any, Any]) -> dict[Any, Any]:
    out: dict[Any, Any] = {}
    for key, value in mapping.items():
        if is_secret_key(key):
            out[key] = REDACTED
        else:
            out[key] = _redact_value(value)
    return out


def redact_secrets(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """屏蔽名字像密钥的字段（包括嵌套字典和列表/元组中的字段）。"""
    return _redact(event_dict)


def configure_logging(settings: Settings, stream: TextIO | None = None) -> None:
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact_secrets,
    ]
    renderers: list[Processor]
    if settings.log_format == "console":
        # ConsoleRenderer 自己渲染 traceback，不能再加 format_exc_info
        renderers = [structlog.dev.ConsoleRenderer()]
    else:
        renderers = [structlog.processors.format_exc_info, structlog.processors.JSONRenderer(ensure_ascii=False)]

    structlog.configure(
        processors=[structlog.stdlib.filter_by_level, *shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, *renderers],
        )
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(settings.log_level)

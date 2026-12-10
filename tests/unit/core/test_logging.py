import io
import json
import logging
from typing import Literal

import structlog

from alphapilot.core.logging import REDACTED, configure_logging, redact_secrets
from alphapilot.core.settings import Settings


def _configure(fmt: Literal["json", "console"] = "json") -> io.StringIO:
    stream = io.StringIO()
    configure_logging(Settings(log_format=fmt, log_level="INFO"), stream=stream)
    return stream


def test_redact_secrets_handles_nested_fields() -> None:
    event = {"event": "x", "api_key": "a", "nested": {"Authorization": "b", "ok": 1}}
    assert redact_secrets(None, "info", event) == {
        "event": "x",
        "api_key": REDACTED,
        "nested": {"Authorization": REDACTED, "ok": 1},
    }


def test_redact_secrets_handles_nested_lists_and_tuples() -> None:
    event = {
        "event": "x",
        "headers": [{"Authorization": "Bearer secret"}, {"X-Request-Id": "req_1"}],
        "items": ({"jwt_keys": ["k1"], "ok": True}, "plain"),
    }
    assert redact_secrets(None, "info", event) == {
        "event": "x",
        "headers": [{"Authorization": REDACTED}, {"X-Request-Id": "req_1"}],
        "items": ({"jwt_keys": REDACTED, "ok": True}, "plain"),
    }


def test_json_lines_carry_context_and_redact_secrets() -> None:
    stream = _configure()
    structlog.get_logger("t").info("研究开始", run_id="run_1", api_key="sk-1")
    record = json.loads(stream.getvalue())
    assert record["event"] == "研究开始"
    assert record["level"] == "info"
    assert record["run_id"] == "run_1"
    assert record["api_key"] == REDACTED
    assert record["timestamp"].endswith("Z")


def test_stdlib_logging_uses_same_format() -> None:
    stream = _configure()
    logging.getLogger("uvicorn").warning("hello %s", "world")
    record = json.loads(stream.getvalue())
    assert record["event"] == "hello world"
    assert record["level"] == "warning"


def test_level_filter() -> None:
    stream = _configure()
    structlog.get_logger("t").debug("hidden")
    assert stream.getvalue() == ""


def test_contextvars_are_merged() -> None:
    stream = _configure()
    with structlog.contextvars.bound_contextvars(job_id="42"):
        structlog.get_logger("t").info("x")
    assert json.loads(stream.getvalue())["job_id"] == "42"


def test_usage_fields_are_not_redacted() -> None:
    stream = _configure()
    structlog.get_logger("t").info(
        "x", max_tokens=4096, api_key_id="k1", idempotency_key="run:1", selected_candidate_keys=["a1b2c3d4e5f6"]
    )
    record = json.loads(stream.getvalue())
    assert (
        record["max_tokens"],
        record["api_key_id"],
        record["idempotency_key"],
        record["selected_candidate_keys"],
    ) == (4096, "k1", "run:1", ["a1b2c3d4e5f6"])


def test_non_string_keys_do_not_break_logging() -> None:
    stream = _configure()
    structlog.get_logger("t").info("x", counts={2026: 3})
    assert json.loads(stream.getvalue())["counts"] == {"2026": 3}


def test_console_format_is_not_json() -> None:
    stream = _configure("console")
    structlog.get_logger("t").info("控制台输出")
    text = stream.getvalue()
    assert "控制台输出" in text
    assert not text.lstrip().startswith("{")

"""测试全局约定（testing-and-evals.md §1）：离线运行、网络哨兵、按目录自动打 marker。"""

import hashlib
import logging
import os
import socket
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import structlog

from alphapilot.core.clock import FrozenClock
from alphapilot.core.settings import get_settings

PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
TESTS_DIR = Path(__file__).resolve().parent

# alphapilot 的模块不得在 import 时读环境变量，所以这几行放在 import 之后也不会有问题
os.environ["AP_OFFLINE"] = "1"
os.environ["AP_ENV"] = "test"


def _clear_proxy_env() -> None:
    """哨兵放行 localhost，本机代理（127.0.0.1）会把请求转发到公网，所以必须清除代理变量。"""
    for name in PROXY_ENV_VARS:
        os.environ.pop(name, None)


_clear_proxy_env()

_MARKER_BY_DIR = {"unit": "unit", "golden": "golden", "agent": "agent", "integration": "integration", "evals": "eval"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """tests/<层>/... 下的用例自动带上该层的 marker。按相对 conftest 所在目录的路径判断，不依赖 rootdir。"""
    for item in items:
        try:
            layer = item.path.resolve().relative_to(TESTS_DIR).parts[0]
        except ValueError:
            continue
        marker = _MARKER_BY_DIR.get(layer)
        if marker:
            item.add_marker(marker)


@pytest.fixture(autouse=True)
def _network_sentinel(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """除 localhost 和 unix socket 之外的 socket.connect / connect_ex 一律抛错；integration 用例不受限制。"""
    if request.node.get_closest_marker("integration"):
        return
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family == socket.AF_UNIX or (isinstance(address, tuple) and address[0] in _LOCAL_HOSTS):
            return
        raise RuntimeError(f"测试中禁止访问网络：{address!r}")

    def guarded_connect(self: socket.socket, address: Any) -> None:
        check(self, address)
        real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        check(self, address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


@pytest.fixture
def frozen_clock() -> FrozenClock:
    """固定在 2026-11-06 10:00（北京时间）的时钟。"""
    return FrozenClock(datetime(2026, 11, 6, 2, 0, tzinfo=UTC))


@pytest.fixture
def rng(request: pytest.FixtureRequest) -> np.random.Generator:
    """按用例 nodeid 经 sha256 派生的确定性随机数生成器（不受 PYTHONHASHSEED 影响）。"""
    digest = hashlib.sha256(request.node.nodeid.encode("utf-8")).digest()
    seed = int.from_bytes(digest[:8], "big")
    return np.random.default_rng(seed)


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    """get_settings() 有进程内缓存；每个用例前后清空，避免环境变量的修改串到别的用例。"""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """configure_logging 会替换 root handler；用例结束后恢复，避免日志写进已经关闭的流。"""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    structlog.reset_defaults()

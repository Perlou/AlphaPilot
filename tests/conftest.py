"""测试全局约定（testing-and-evals.md §1）：离线运行、网络哨兵、按目录自动打 marker。"""

import os
import socket
from typing import Any

import pytest

# alphapilot 的模块不得在 import 时读环境变量，所以这两行放在 import 之后也不会有问题
os.environ["AP_OFFLINE"] = "1"
os.environ["AP_ENV"] = "test"

_MARKER_BY_DIR = {"unit": "unit", "golden": "golden", "agent": "agent", "integration": "integration", "evals": "eval"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """tests/<层>/... 下的用例自动带上该层的 marker。按相对 tests/ 的路径判断，不受仓库所在目录名影响。"""
    tests_dir = config.rootpath / "tests"
    for item in items:
        try:
            layer = item.path.relative_to(tests_dir).parts[0]
        except ValueError:
            continue
        marker = _MARKER_BY_DIR.get(layer)
        if marker:
            item.add_marker(marker)


@pytest.fixture(autouse=True)
def _network_sentinel(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """除 localhost 和 unix socket 之外的 socket.connect 一律抛错；integration 用例不受限制。"""
    if request.node.get_closest_marker("integration"):
        return
    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> None:
        if self.family == socket.AF_UNIX or (isinstance(address, tuple) and address[0] in _LOCAL_HOSTS):
            real_connect(self, address)
            return
        raise RuntimeError(f"测试中禁止访问网络：{address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded)

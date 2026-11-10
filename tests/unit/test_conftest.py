import os
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest


def test_offline_mode_is_forced() -> None:
    assert os.environ["AP_OFFLINE"] == "1"
    assert os.environ["AP_ENV"] == "test"


def test_proxy_env_is_cleared() -> None:
    names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    # 只比较变量名列表：直接断言 `name not in os.environ` 失败时 pytest 会把整个环境（含密钥）打进日志
    assert [name for name in names if name in os.environ] == []


def test_network_sentinel_blocks_remote_connect() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        with pytest.raises(RuntimeError, match="禁止访问网络"):
            sock.connect(("203.0.113.1", 80))  # TEST-NET-3 文档地址段


def test_network_sentinel_blocks_connect_ex() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        with pytest.raises(RuntimeError, match="禁止访问网络"):
            sock.connect_ex(("203.0.113.1", 80))


def test_network_sentinel_allows_localhost() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=1):
            pass


def test_layer_marker_is_applied(request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("unit") is not None


def test_layer_marker_does_not_depend_on_rootdir() -> None:
    added: list[str] = []
    inside = SimpleNamespace(path=conftest.TESTS_DIR / "integration" / "test_x.py", add_marker=added.append)
    outside = SimpleNamespace(path=Path("/elsewhere/test_y.py"), add_marker=added.append)
    conftest.pytest_collection_modifyitems([inside, outside])  # type: ignore[list-item]
    assert added == ["integration"]

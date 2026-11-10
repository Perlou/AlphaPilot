import os
import socket

import pytest


def test_offline_mode_is_forced() -> None:
    assert os.environ["AP_OFFLINE"] == "1"


def test_network_sentinel_blocks_remote_connect() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        with pytest.raises(RuntimeError, match="禁止访问网络"):
            sock.connect(("203.0.113.1", 80))  # TEST-NET-3 文档地址段


def test_network_sentinel_allows_localhost() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=1):
            pass


def test_layer_marker_is_applied(request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("unit") is not None

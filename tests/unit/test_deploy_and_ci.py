"""部署探针与 CI 覆盖率门禁脚本单元测试（Worker healthz/metrics、MCP healthz、check_coverage.py）。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.mcp.auth import InMemoryApiKeyRepository
from alphapilot.mcp.server import build_http_app
from alphapilot.mcp.sessions import SessionRegistry
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.tools.catalog import build_default_registry
from alphapilot.tools.gateway import InProcessGateway
from alphapilot.tools.memory_store import InMemoryStores
from alphapilot.worker.health import WorkerHealthServer, WorkerHealthSnapshot, parse_request_target
from alphapilot.worker.runner import WorkerRunner

ROOT = Path(__file__).resolve().parents[2]


def _load_check_coverage_module() -> Any:
    script_path = ROOT / "scripts" / "check_coverage.py"
    spec = importlib.util.spec_from_file_location("check_coverage_mod", script_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeSession:
    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, _stmt: object) -> object:
        if self._fail:
            raise RuntimeError("db unreachable")
        return 1


@pytest.mark.unit
def test_parse_request_target() -> None:
    assert parse_request_target(b"GET /healthz?verbose=1 HTTP/1.1\r\n") == ("GET", "/healthz")
    assert parse_request_target(b"POST /metrics HTTP/1.1\r\n") == ("POST", "/metrics")
    assert parse_request_target(b"INVALID") == ("", "")


@pytest.mark.unit
async def test_worker_health_server_routes() -> None:
    healthy = WorkerHealthSnapshot(
        ok=True,
        worker_id="w-1",
        inflight=2,
        last_tick_age_s=1.25,
        db_ok=True,
    )
    server = WorkerHealthServer(check_fn=lambda: _async_return(healthy))

    status, ctype, body = await server.handle_request("GET", "/healthz")
    assert status == "200 OK"
    assert "application/json" in ctype
    payload = json.loads(body.decode("utf-8"))
    assert payload["status"] == "ok"
    assert payload["worker_id"] == "w-1"
    assert payload["inflight"] == 2
    assert payload["db"] == "ok"

    m_status, m_ctype, m_body = await server.handle_request("GET", "/metrics")
    assert m_status == "200 OK"
    assert "text/plain" in m_ctype
    assert len(m_body) > 0

    nf_status, _, _ = await server.handle_request("GET", "/unknown")
    assert nf_status == "404 Not Found"

    ma_status, _, _ = await server.handle_request("POST", "/healthz")
    assert ma_status == "405 Method Not Allowed"

    unhealthy = WorkerHealthSnapshot(
        ok=False,
        worker_id="w-1",
        inflight=0,
        last_tick_age_s=45.0,
        db_ok=False,
        detail="db_error: timeout",
    )
    bad_server = WorkerHealthServer(check_fn=lambda: _async_return(unhealthy))
    bad_status, _, bad_body = await bad_server.handle_request("GET", "/healthz")
    assert bad_status == "503 Service Unavailable"
    assert json.loads(bad_body.decode("utf-8"))["status"] == "unhealthy"


async def _async_return(val: WorkerHealthSnapshot) -> WorkerHealthSnapshot:
    return val


@pytest.mark.unit
async def test_worker_runner_check_health_states() -> None:
    runner_ok = WorkerRunner(
        database_url="postgresql+psycopg://ap:ap@localhost:5432/ap",
        session_factory=lambda: _FakeSession(fail=False),  # type: ignore[arg-type]
        handlers={},
        health_max_lag_s=30.0,
    )
    snap_ok = await runner_ok.check_health()
    assert snap_ok.ok is True
    assert snap_ok.db_ok is True

    # 模拟主循环卡死超过阈值
    runner_ok._last_loop_tick -= 60.0
    snap_stale = await runner_ok.check_health()
    assert snap_stale.ok is False
    assert snap_stale.detail is not None
    assert "claim_loop_stale" in snap_stale.detail

    # 模拟数据库不可达
    runner_bad_db = WorkerRunner(
        database_url="postgresql+psycopg://ap:ap@localhost:5432/ap",
        session_factory=lambda: _FakeSession(fail=True),  # type: ignore[arg-type]
        handlers={},
    )
    snap_db = await runner_bad_db.check_health()
    assert snap_db.ok is False
    assert snap_db.db_ok is False


@pytest.mark.unit
async def test_mcp_http_healthz_bypasses_api_key() -> None:
    panel = synthetic_panel()
    split = qtc09_split(data_end=panel.dates[-1].date())
    stores = InMemoryStores()
    services = stores.build_services(panel, known_biases=[])
    gw = InProcessGateway(build_default_registry())
    sessions = SessionRegistry(stores=stores, services=services, snapshot_id="snap_test", split=split)
    repo = InMemoryApiKeyRepository()
    repo.add(key_id="k1", user_id="u1", raw_key="secret-test-key")
    app = build_http_app("research", gw, sessions, repo)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # /healthz 无需 API key
        r_health = await client.get("/healthz")
        assert r_health.status_code == 200
        data = r_health.json()
        assert data["status"] == "ok"
        assert data["service"] == "mcp"
        assert data["profile"] == "research"

        # 其他路径未带 API key 仍严格返回 401
        r_unauth = await client.post("/mcp", json={})
        assert r_unauth.status_code == 401


@pytest.mark.unit
def test_check_coverage_script_passes_and_fails(tmp_path: Path) -> None:
    mod = _load_check_coverage_module()
    xml_text = """<?xml version="1.0" ?>
    <coverage line-rate="0.8" branch-rate="0.5">
      <packages>
        <package name="core">
          <classes>
            <class filename="src/alphapilot/core/ids.py">
              <lines>
                <line number="1" hits="1"/>
                <line number="2" hits="1" branch="true" condition-coverage="100% (2/2)"/>
                <line number="3" hits="1"/>
              </lines>
            </class>
          </classes>
        </package>
        <package name="tools">
          <classes>
            <class filename="alphapilot/tools/guards.py">
              <lines>
                <line number="1" hits="1"/>
                <line number="2" hits="0" branch="true" condition-coverage="0% (0/2)"/>
              </lines>
            </class>
          </classes>
        </package>
      </packages>
    </coverage>
    """
    xml_file = tmp_path / "cov.xml"
    xml_file.write_text(xml_text, encoding="utf-8")

    # core = (3+2)/(3+2) = 100%, tools = (1+0)/(2+2) = 25%, total = 6/9 = 66.67%
    assert mod.main([str(xml_file), "--package", "core=85"]) == 0
    assert mod.main([str(xml_file), "--package", "core=85", "--package", "tools=85"]) == 1
    assert mod.main([str(xml_file), "--overall", "60"]) == 0
    assert mod.main([str(xml_file), "--overall", "75"]) == 1


@pytest.mark.unit
def test_deploy_compose_and_dockerfile_contracts() -> None:
    compose = yaml.safe_load((ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert {"postgres", "migrate", "api", "worker", "mcp", "web"} <= set(services)
    assert services["mcp"]["profiles"] == ["mcp"]
    assert {"pgdata", "lake", "outputs"} <= set(compose["volumes"])
    assert "9101/healthz" in " ".join(services["worker"]["healthcheck"]["test"])
    assert "8000/readyz" in " ".join(services["api"]["healthcheck"]["test"])
    assert "8765/healthz" in " ".join(services["mcp"]["healthcheck"]["test"])

    compose_e2e = yaml.safe_load((ROOT / "deploy" / "compose.e2e.yaml").read_text(encoding="utf-8"))
    assert compose_e2e["services"]["api"]["build"]["target"] == "e2e"
    assert "e2e_backend.py" in " ".join(compose_e2e["services"]["api"]["command"])

    dockerfile = (ROOT / "deploy" / "Dockerfile.api").read_text(encoding="utf-8")
    assert "AS builder" in dockerfile
    assert "AS e2e" in dockerfile
    assert "AS runtime" in dockerfile
    assert dockerfile.rfind("AS runtime") > dockerfile.rfind("AS e2e")
    assert "USER alphapilot" in dockerfile


@pytest.mark.unit
def test_github_actions_workflows_contracts() -> None:
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    expected_jobs = {
        "lint",
        "typecheck",
        "test",
        "integration",
        "web",
        "docs",
        "eval-smoke",
        "coverage-gate",
        "e2e",
        "eval-stats",
    }
    assert expected_jobs <= set(ci["jobs"])
    assert ci["jobs"]["eval-smoke"]["needs"] == ["test"]
    assert set(ci["jobs"]["coverage-gate"]["needs"]) == {"test", "integration"}

    vnpy_wf = yaml.safe_load((ROOT / ".github" / "workflows" / "vnpy-compat.yml").read_text(encoding="utf-8"))
    assert "vnpy-compat" in vnpy_wf["jobs"]

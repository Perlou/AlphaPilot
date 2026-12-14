"""MCP Server Schema Parity、InProcess vs MCPGateway Parity、HTTP 鉴权与真实 stdio 冒烟测试。"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.memory import create_client_server_memory_streams
from starlette.testclient import TestClient

from alphapilot.core.clock import FrozenClock
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.mcp import (
    InMemoryApiKeyRepository,
    MCPGateway,
    SessionRegistry,
    build_http_app,
    build_server,
    current_mcp_actor,
)
from alphapilot.quant.dsl.canonical import canonical_hash
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.tools import (
    Actor,
    BudgetView,
    FactorRecord,
    InMemoryOpsDataStore,
    InMemoryStores,
    InProcessGateway,
    ToolContext,
    ToolErrorCode,
    build_default_registry,
)

EXPECTED_RESEARCH_WIRES: set[str] = {
    "data_describe",
    "data_query",
    "factor_validate",
    "factor_evaluate",
    "factor_correlate",
    "backtest_run",
    "stats_correct",
    "research_trials",
    "registry_list",
    "registry_propose",
    "rag_search_reports",
    "alt_sentiment_summary",
}

EXPECTED_OPS_WIRES: set[str] = {
    "trade_state",
    "trade_orders",
    "monitor_alerts",
    "monitor_factor_health",
    "report_verify_numbers",
    "rag_search_reports",
    "alt_sentiment_summary",
}


@pytest.fixture(scope="module")
def synth_panel() -> Any:
    return synthetic_panel(n=40, seed=19)


def _build_env(
    panel: Any,
    *,
    actor_resolver: Any = None,
) -> tuple[InProcessGateway, SessionRegistry, InMemoryStores]:
    clock = FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC))
    ops_store = InMemoryOpsDataStore(
        trade_states={
            "paper-main": {
                "as_of": "2026-11-06",
                "nav": 1.05,
                "cash": 500_000.0,
                "gross": 0.5,
                "n_positions": 0,
                "positions": [],
                "kill_switch": {"active": False, "reason": None, "since": None},
                "last_reconcile": {"date": "2026-11-06", "status": "ok"},
            }
        }
    )
    stores = InMemoryStores(
        clock=clock,
        seed_factors=[
            FactorRecord(1, "prod_vol", "-ts_std(ret, 20)", canonical_hash("-ts_std(ret, 20)"), "dsl", "production"),
        ],
        ops_store=ops_store,
    )
    services = stores.build_services(panel, known_biases=["测试已知偏差 2024-12-31"])
    gw = InProcessGateway(build_default_registry())
    split = qtc09_split(data_end=panel.dates[-1].date())
    sessions = SessionRegistry(
        stores=stores,
        services=services,
        snapshot_id="snap_mcp_test",
        split=split,
        default_trial_budget=20,
        actor_resolver=actor_resolver,
    )
    return gw, sessions, stores


@asynccontextmanager
async def _connected_mcp_client(server: Any) -> AsyncIterator[ClientSession]:
    """用内存双向流将 MCPServer 与 ClientSession 连接起来，无需真实子进程或端口。"""
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        c_read, c_write = client_streams
        s_read, s_write = server_streams
        init_opts = server._lowlevel_server.create_initialization_options()

        async def _serve() -> None:
            await server._lowlevel_server.run(s_read, s_write, init_opts)

        async with anyio.create_task_group() as tg:
            tg.start_soon(_serve)
            async with ClientSession(c_read, c_write) as client:
                await client.initialize()
                try:
                    yield client
                finally:
                    tg.cancel_scope.cancel()


async def test_mcp_tools_list_and_flat_schema_parity(synth_panel: Any) -> None:
    """验证 research=10 / ops=5、无 internal 工具、无 params 嵌套包装，且 schema 与 input_model 等价。"""
    gw, sessions, _ = _build_env(synth_panel)
    srv_res = build_server("research", gw, sessions)
    srv_ops = build_server("ops", gw, sessions)

    # research profile
    res_tools = await srv_res.list_tools()
    res_names = {t.name for t in res_tools}
    assert res_names == EXPECTED_RESEARCH_WIRES
    assert "holdout_evaluate" not in res_names
    assert "registry_register" not in res_names
    assert "ops_propose" not in res_names

    for tool in res_tools:
        spec = gw.registry.resolve(tool.name)
        model_schema = spec.input_model.model_json_schema()
        mcp_schema = tool.input_schema
        assert "params" not in mcp_schema.get("properties", {})
        assert set(mcp_schema.get("properties", {}).keys()) == set(model_schema.get("properties", {}).keys())
        assert set(mcp_schema.get("required", [])) == set(model_schema.get("required", []))

    # ops profile
    ops_tools = await srv_ops.list_tools()
    ops_names = {t.name for t in ops_tools}
    assert ops_names == EXPECTED_OPS_WIRES
    for tool in ops_tools:
        spec = gw.registry.resolve(tool.name)
        model_schema = spec.input_model.model_json_schema()
        mcp_schema = tool.input_schema
        assert "params" not in mcp_schema.get("properties", {})
        assert set(mcp_schema.get("properties", {}).keys()) == set(model_schema.get("properties", {}).keys())
        assert set(mcp_schema.get("required", [])) == set(model_schema.get("required", []))


async def test_inprocess_vs_mcp_gateway_parity_and_interactive_session(synth_panel: Any) -> None:
    """同一组调用分别走 InProcessGateway 与 MCPGateway，数据与错误码逐字段一致，且会话映射为 interactive run。"""
    # A. InProcessGateway 侧
    gw_a, _sessions_a, stores_a = _build_env(synth_panel)
    split = qtc09_split(data_end=synth_panel.dates[-1].date())
    services_a = stores_a.build_services(synth_panel, known_biases=["测试已知偏差 2024-12-31"])
    ctx_a = ToolContext(
        run_id="run_inproc",
        actor=Actor(kind="mcp-client", id="mcp-client:local", roles=frozenset({"admin"})),
        profile="research",
        snapshot_id="snap_mcp_test",
        split=split,
        budget=BudgetView(trials_max=20, trials_used=0),
        ledger=stores_a.ledger,
        clock=stores_a.clock,
        services=services_a,
    )

    # B. MCPGateway 侧
    gw_b, sessions_b, stores_b = _build_env(synth_panel)
    srv_b = build_server("research", gw_b, sessions_b)

    async with _connected_mcp_client(srv_b) as client:
        mcp_gw = MCPGateway(client, gw_b.registry)

        # 1. data.describe
        r_a = gw_a.call("data.describe", {}, ctx_a)
        r_b = await mcp_gw.acall("data.describe", {})
        assert r_a.ok is True
        assert r_b.ok is True
        assert r_b.data == r_a.data

        # 2. registry.list
        l_a = gw_a.call("registry.list", {}, ctx_a)
        l_b = await mcp_gw.acall("registry.list", {})
        assert l_b.data == l_a.data

        # 3. factor.validate
        v_a = gw_a.call("factor.validate", {"expr": "-ts_std(ret, 15)"}, ctx_a)
        v_b = await mcp_gw.acall("factor.validate", {"expr": "-ts_std(ret, 15)"})
        assert v_b.data == v_a.data

        # 4. factor.evaluate
        e_a = gw_a.call("factor.evaluate", {"expr": "-ts_std(ret, 15)"}, ctx_a)
        e_b = await mcp_gw.acall("factor.evaluate", {"expr": "-ts_std(ret, 15)"})
        assert e_a.ok is True
        assert e_b.ok is True
        assert e_b.data == e_a.data

        # 5. stats.correct
        s_a = gw_a.call("stats.correct", {"trial_ids": [1]}, ctx_a)
        s_b = await mcp_gw.acall("stats.correct", {"trial_ids": [1]})
        assert s_b.data == s_a.data

        # 6. research.trials（mcp-client 脱敏一致）
        t_a = gw_a.call("research.trials", {}, ctx_a)
        t_b = await mcp_gw.acall("research.trials", {})
        assert t_b.data == t_a.data

        # 7. 错误路径 parity：非法 DSL -> isError=True 且错误码 E_DSL_INVALID 一致
        err_a = gw_a.call("factor.evaluate", {"expr": "__import__('os')"}, ctx_a)
        err_b = await mcp_gw.acall("factor.evaluate", {"expr": "__import__('os')"})
        assert err_a.ok is False
        assert err_b.ok is False
        assert err_a.error is not None
        assert err_b.error is not None
        assert err_b.error.code == err_a.error.code == ToolErrorCode.DSL_INVALID

    # 验证外部会话映射为 interactive run，关闭后状态变为 completed 且带 manifest
    runs = sessions_b.list_runs()
    assert len(runs) == 1
    assert runs[0].kind == "interactive"
    assert runs[0].status == "running"
    assert runs[0].max_trials == 20
    assert stores_b.ledger.count(window="IS") == 1

    closed = sessions_b.close_all()
    assert len(closed) == 1
    assert closed[0].status == "completed"
    assert closed[0].manifest is not None


def test_mcp_http_api_key_middleware_auth_and_holdout_scope_reject(synth_panel: Any) -> None:
    """验证 streamable-http 的 ApiKeyMiddleware：缺 key 401、holdout:read 403、角色不足 403、合法 key 通过。"""
    gw, sessions, _ = _build_env(synth_panel, actor_resolver=current_mcp_actor.get)
    keys = InMemoryApiKeyRepository()
    keys.add(key_id="k_ok", user_id="usr_1", raw_key="secret-research-key", roles=frozenset({"researcher"}))
    keys.add(
        key_id="k_ho",
        user_id="usr_2",
        raw_key="secret-holdout-key",
        roles=frozenset({"admin"}),
        scopes=frozenset({"holdout:read"}),
    )
    keys.add(key_id="k_viewer", user_id="usr_3", raw_key="secret-viewer-key", roles=frozenset({"viewer"}))

    app = build_http_app("research", gw, sessions, keys, host="127.0.0.1")
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "0.1.0"},
        },
    }
    headers_base = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # 1. 无 key -> 401
        r_no = client.post("/mcp", json=init_body, headers=headers_base)
        assert r_no.status_code == 401

        # 2. 错误 key -> 401
        r_bad = client.post("/mcp", json=init_body, headers={**headers_base, "X-API-Key": "wrong-key"})
        assert r_bad.status_code == 401

        # 3. 带 holdout:read scope -> 403 E_PROFILE_FORBIDDEN
        r_ho = client.post("/mcp", json=init_body, headers={**headers_base, "X-API-Key": "secret-holdout-key"})
        assert r_ho.status_code == 403
        assert r_ho.json()["error"] == ToolErrorCode.PROFILE_FORBIDDEN

        # 4. 角色不足 -> 403
        r_role = client.post(
            "/mcp",
            json=init_body,
            headers={**headers_base, "Authorization": "Bearer secret-viewer-key"},
        )
        assert r_role.status_code == 403

        # 5. DNS rebinding 防护：非法 Host 头返回 421
        r_host = client.post(
            "/mcp",
            json=init_body,
            headers={**headers_base, "X-API-Key": "secret-research-key", "Host": "evil.example.com"},
        )
        assert r_host.status_code == 421

        # 6. 合法 key（X-API-Key 与 Bearer 均支持）-> 200
        r_ok = client.post("/mcp", json=init_body, headers={**headers_base, "X-API-Key": "secret-research-key"})
        assert r_ok.status_code == 200
        r_bearer = client.post(
            "/mcp",
            json=init_body,
            headers={**headers_base, "Authorization": "Bearer secret-research-key"},
        )
        assert r_bearer.status_code == 200


@pytest.mark.slow
async def test_mcp_stdio_real_subprocess_smoke() -> None:
    """真实 stdio 子进程冒烟：拉起 `ap mcp serve --profile research --synthetic` 并通过 MCP 客户端调用工具。"""
    env = {**os.environ, "AP_OFFLINE": "1", "PYTHONUNBUFFERED": "1"}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "alphapilot.cli.main", "mcp", "serve", "--profile", "research", "--synthetic"],
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream), ClientSession(read_stream, write_stream) as session:
        await session.initialize()
        listed = await session.list_tools()
        assert {t.name for t in listed.tools} == EXPECTED_RESEARCH_WIRES

        val_res = await session.call_tool("factor_validate", {"expr": "-ts_std(ret, 20)"})
        assert val_res.is_error is False
        assert val_res.structured_content is not None
        assert val_res.structured_content["valid"] is True

        eval_res = await session.call_tool("factor_evaluate", {"expr": "-ts_std(ret, 20)"})
        assert eval_res.is_error is False
        assert eval_res.structured_content is not None
        assert eval_res.structured_content["trial_id"] == 1
        assert eval_res.structured_content["status"] == "ok"

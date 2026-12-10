"""5 个 Ops 只读工具与 report.verify_numbers 算法单元测试（tools-and-mcp.md §3.2）。"""

from __future__ import annotations

from datetime import UTC, datetime

from alphapilot.core.clock import FrozenClock
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.tools import (
    Actor,
    BudgetView,
    InMemoryOpsDataStore,
    InMemoryStores,
    InProcessGateway,
    ToolContext,
    ToolErrorCode,
    build_default_registry,
    verify_numbers_against_source,
)


def _ops_env() -> tuple[InProcessGateway, ToolContext]:
    ops_store = InMemoryOpsDataStore(
        trade_states={
            "paper-main": {
                "as_of": "2026-11-06",
                "nav": 1.1523,
                "cash": 120_000.0,
                "gross": 0.88,
                "n_positions": 1,
                "positions": [
                    {"symbol": "600519.SH", "qty": 100, "frozen_qty": 0, "weight": 0.15, "pnl": 3500.0},
                ],
                "kill_switch": {"active": False, "reason": None, "since": None},
                "last_reconcile": {"date": "2026-11-06", "status": "ok"},
            }
        },
        orders={
            "paper-main": [
                {
                    "order_id": "ord_1",
                    "symbol": "600519.SH",
                    "direction": "BUY",
                    "volume": 100,
                    "price": 1500.0,
                    "status": "ALL_TRADED",
                    "traded": 100,
                    "ts": "2026-11-06T09:35:00+08:00",
                },
                {
                    "order_id": "ord_2",
                    "symbol": "000001.SZ",
                    "direction": "SELL",
                    "volume": 200,
                    "price": 11.2,
                    "status": "CANCELLED",
                    "traded": 0,
                    "ts": "2026-11-05T14:50:00+08:00",
                },
            ]
        },
        alerts=[
            {
                "alert_id": "al_1",
                "fingerprint": "fp_dd",
                "severity": "P1",
                "title": "回撤触发预警",
                "detail": "日内亏损超 3%",
                "first_seen": "2026-11-06T10:00:00Z",
                "last_seen": "2026-11-06T10:05:00Z",
                "count": 2,
                "status": "open",
            },
            {
                "alert_id": "al_2",
                "fingerprint": "fp_psi",
                "severity": "P2",
                "title": "因子分布偏移",
                "detail": "PSI=0.22",
                "first_seen": "2026-11-01T10:00:00Z",
                "last_seen": "2026-11-01T10:00:00Z",
                "count": 1,
                "status": "acked",
            },
        ],
        factor_health=[
            {
                "factor": "lowvol_20",
                "ic_long": 0.035,
                "ic_recent": 0.028,
                "pos_ratio_recent": 0.67,
                "status": "healthy",
                "psi": 0.08,
                "psi_status": "stable",
            }
        ],
        daily_reports={"2026-11-06": "净值 1.1523，收益 12.34%，成交额 150000 元，最大回撤 -5.2%，成本 15bp"},
    )
    panel = synthetic_panel(n=20, seed=3)
    stores = InMemoryStores(clock=FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC)), ops_store=ops_store)
    services = stores.build_services(panel)
    ctx = ToolContext(
        run_id="run_ops",
        actor=Actor(kind="mcp-client", id="mcp-client:ops", roles=frozenset({"researcher"})),
        profile="ops",
        snapshot_id="snap_ops",
        split=qtc09_split(data_end=panel.dates[-1].date()),
        budget=BudgetView(trials_max=20, trials_used=0),
        ledger=stores.ledger,
        clock=stores.clock,
        services=services,
    )
    return InProcessGateway(build_default_registry()), ctx


def test_ops_trade_state_orders_alerts_and_factor_health() -> None:
    gw, ctx = _ops_env()

    st = gw.call_or_raise("trade.state", {"account": "paper-main"}, ctx)
    assert st.data is not None
    assert st.data["positions"][0]["symbol"] == "600519.SH"
    assert gw.call("trade.state", {"account": "missing"}, ctx).error is not None

    ords = gw.call_or_raise("trade.orders", {"date": "2026-11-06", "status": "ALL_TRADED"}, ctx)
    assert ords.data is not None
    assert len(ords.data["items"]) == 1
    assert ords.data["items"][0]["order_id"] == "ord_1"

    alerts_p1 = gw.call_or_raise("monitor.alerts", {"status": "open", "severity": "P1"}, ctx)
    assert alerts_p1.data is not None
    assert len(alerts_p1.data["items"]) == 1

    fh = gw.call_or_raise("monitor.factor_health", {"factor": "lowvol_20", "recent": 6}, ctx)
    assert fh.data is not None
    assert fh.data["items"][0]["status"] == "healthy"
    fh_miss = gw.call("monitor.factor_health", {"factor": "nonexistent"}, ctx)
    assert fh_miss.ok is False
    assert fh_miss.error is not None
    assert fh_miss.error.code == ToolErrorCode.NOT_FOUND


def test_report_verify_numbers_scales_and_unsourced_detection() -> None:
    gw, ctx = _ops_env()

    # 匹配：12.3%（四舍五入自 12.34%，容差 0.05%）、15万（=150000）、-5.2%、15bp；忽略标题编号/日期/代码
    ok_res = gw.call_or_raise(
        "report.verify_numbers",
        {
            "text": "## 1. 日报 2026-11-06\n股票 600519.SH 组合净值 1.1523，收益 12.3%，成交 15万，成本 0.0015。",
            "source": {"kind": "daily_report", "id": "2026-11-06"},
        },
        ctx,
    )
    assert ok_res.data is not None
    assert ok_res.data["ok"] is True
    assert ok_res.data["issues"] == []

    # 编造数字 23.5% 被检出
    bad_res = gw.call_or_raise(
        "report.verify_numbers",
        {
            "text": "年化收益 23.5%，净值 1.1523",
            "source": {"kind": "text", "text": "净值 1.1523，年化收益 12.1%"},
        },
        ctx,
    )
    assert bad_res.data is not None
    assert bad_res.data["ok"] is False
    assert [i["token"] for i in bad_res.data["issues"]] == ["23.5%"]

    # 直接单元测试“亿”单位换算
    n, issues = verify_numbers_against_source("总市值 2.5亿", "总市值 250000000 元")
    assert n == 1
    assert issues == []

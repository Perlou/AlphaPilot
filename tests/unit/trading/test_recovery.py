"""幂等下单、事件日志回放、从交易所恢复、引擎异常隔离测试（迁移自 mini_trader/tests/test_recovery.py）。"""

import asyncio
import threading
from pathlib import Path
from typing import Any

from alphapilot.trading import (
    OMS,
    Direction,
    EventEngine,
    JsonlEventLog,
    MockExchange,
    MockGateway,
    OrderRequest,
    SqliteEventLog,
    Status,
    TradingSystem,
    rebuild_oms,
    reconcile_positions,
    record,
    recover_from_exchange,
    send_with_confirm,
)

SYM = "600000.SSE"


async def _setup(**gw: Any) -> tuple[EventEngine, MockExchange, MockGateway, OMS]:
    engine = EventEngine(timer_interval=None)
    ex = MockExchange()
    ex.set_market(SYM, 10.0)
    gateway = MockGateway(engine, ex, **gw)
    oms = OMS()
    engine.register("order", lambda e: oms.on_order(e.data))
    engine.register("trade", lambda e: oms.on_trade(e.data))
    engine.start()
    await gateway.connect()
    return engine, ex, gateway, oms


def _req(coid: str, volume: float = 100) -> OrderRequest:
    return OrderRequest(SYM, Direction.LONG, 10.01, volume, client_order_id=coid)


async def test_lost_request_is_resent_once() -> None:
    engine, ex, gw, oms = await _setup()
    ex.inject("lost_request")
    r = _req("C1")
    oms.create_order(r)
    res = await send_with_confirm(gw, oms, r, timeout=0.2)
    await engine.join()
    await engine.stop()
    assert res.outcome == "resent"
    assert res.attempts == 2
    assert len(ex.query_trades("C1")) == 1
    assert oms.positions.get(SYM).volume == 100


async def test_lost_response_is_not_resent() -> None:
    engine, ex, gw, oms = await _setup()
    ex.inject("lost_response")
    r = _req("C1")
    oms.create_order(r)
    res = await send_with_confirm(gw, oms, r, timeout=0.2)
    await engine.join()
    await engine.stop()
    assert res.outcome == "confirmed_after_timeout"
    assert len(ex.query_orders()) == 1
    assert oms.orders["C1"].status is Status.ALL_TRADED
    assert oms.positions.get(SYM).volume == 100


async def test_real_latency_timeout_then_query() -> None:
    engine, ex, gw, oms = await _setup(response_latency=0.3)
    r = _req("C1")
    oms.create_order(r)
    res = await send_with_confirm(gw, oms, r, timeout=0.1)
    await engine.join()
    await engine.stop()
    assert res.outcome == "confirmed_after_timeout"
    assert len(ex.query_orders()) == 1


async def test_query_failure_marks_unknown() -> None:
    engine, ex, gw, oms = await _setup()
    ex.inject("lost_response")
    r = _req("C1")
    oms.create_order(r)

    async def broken(_coid: str) -> Any:
        raise ConnectionError("查询失败")

    gw.query_order = broken  # type: ignore[method-assign, assignment]
    res = await send_with_confirm(gw, oms, r, timeout=0.2)
    await engine.stop()
    assert res.outcome == "unknown"
    assert "C1" in oms.unknown_orders


def test_reconcile_positions() -> None:
    diffs = reconcile_positions({"a|LONG": 3, "b|LONG": 1}, {"a|LONG": 2, "b|LONG": 1, "c|SHORT": 1})
    assert [d["position"] for d in diffs] == ["a|LONG", "c|SHORT"]


async def test_recover_after_disconnect_with_dropped_reports() -> None:
    engine, ex, gw, oms = await _setup()
    ex.set_market(SYM, 10.0, ask=10.05)
    r = _req("C1", 300)
    oms.create_order(r)
    await send_with_confirm(gw, oms, r)
    await engine.join()
    ex.disconnect()
    ex.set_market(SYM, 10.0, ask=10.01)
    await engine.join()
    assert oms.positions.get(SYM).volume == 0
    ex.reconnect()
    report = await recover_from_exchange(oms, gw)
    await engine.stop()
    assert report.diffs_before
    assert report.trades_applied == 1
    assert report.safe_to_resume
    assert oms.orders["C1"].status is Status.ALL_TRADED
    assert oms.positions.get(SYM).volume == 300


async def test_recover_detects_unexplained_diff() -> None:
    engine, ex, gw, oms = await _setup()
    r = _req("C1", 100)
    oms.create_order(r)
    await send_with_confirm(gw, oms, r)
    await engine.join()
    ex.adjust_position(SYM, Direction.LONG, -100)
    report = await recover_from_exchange(oms, gw)
    await engine.stop()
    assert not report.safe_to_resume
    assert oms.positions.get(SYM).volume == 0


async def test_replay_with_orphan_and_duplicates_is_idempotent() -> None:
    engine, ex, gw, oms = await _setup()
    r = _req("C1", 100)
    oms.create_order(r)
    await send_with_confirm(gw, oms, r)
    ex.submit(_req("MANUAL-1", 200))
    await engine.join()
    fresh = OMS()
    rep1 = await recover_from_exchange(fresh, gw)
    rep2 = await recover_from_exchange(fresh, gw)
    await engine.stop()
    assert rep1.orders_adopted == 2
    assert rep2.trades_applied == 0
    assert fresh.orders["MANUAL-1"].traded == 200
    assert fresh.positions.get(SYM).volume == 300


def test_event_log_roundtrip(tmp_path: Path) -> None:
    for log in (JsonlEventLog(tmp_path / "ev.jsonl"), SqliteEventLog(tmp_path / "ev.db")):
        ex = MockExchange()
        live = OMS()

        def on_report(kind: str, data: Any, log: Any = log, live: OMS = live) -> None:
            if kind in ("order", "trade"):
                record(log, kind, data)
                getattr(live, f"on_{kind}")(data)

        ex.add_listener(on_report)
        ex.set_market(SYM, 10.0, ask=10.01, ask_volume=200)
        r = _req("C1", 500)
        record(log, "order_request", r)
        live.create_order(r)
        ex.submit(r)
        rebuilt = rebuild_oms(log)
        assert rebuilt.orders["C1"].status is Status.PART_TRADED
        assert live.orders["C1"].status is Status.PART_TRADED
        assert rebuilt.positions.to_volume_map() == live.positions.to_volume_map()


def test_jsonl_torn_tail_is_repaired_on_open(tmp_path: Path) -> None:
    path = tmp_path / "ev.jsonl"
    log = JsonlEventLog(path)
    log.append("order_request", {"a": 1})
    with path.open("a", encoding="utf-8") as f:
        f.write('{"seq": 2, "type": "tra')

    reopened = JsonlEventLog(path)
    assert reopened.repaired_bytes > 0
    reopened.append("trade", {"b": 2})
    assert [r["type"] for r in JsonlEventLog(path).replay()] == ["order_request", "trade"]


async def test_recovery_marks_missing_acked_order_cancelled_not_crash() -> None:
    engine, ex, gw, oms = await _setup()
    ex.set_market(SYM, 10.0, ask=10.05)
    r = _req("C1", 100)
    oms.create_order(r)
    await send_with_confirm(gw, oms, r)
    await engine.join()
    await gw.close()
    ex.settle()
    ex.set_market(SYM, 10.0)
    report = await recover_from_exchange(oms, gw)
    await engine.stop()
    assert report.orders_missing == 1
    assert oms.orders["C1"].status is Status.CANCELLED


async def test_startup_recovery_does_not_cancel_resting_orders() -> None:
    ex = MockExchange()
    ex.set_market(SYM, 10.0, ask=10.05)
    ex.submit(_req("C1", 100))
    system = TradingSystem(ex, timer_interval=None)
    system.risk.halt("启动恢复中", notify=False)
    await system.start()
    report = await recover_from_exchange(system.oms, system.gateway)
    await system.stop()
    q = ex.query_order("C1")
    assert q is not None
    assert q.status is Status.NOT_TRADED
    assert report.orders_adopted == 1


async def test_recovery_written_to_log_survives_second_crash(tmp_path: Path) -> None:
    engine, ex, gw, oms = await _setup()
    log = JsonlEventLog(tmp_path / "ev.jsonl")
    ex.set_market(SYM, 10.0, ask=10.05)
    r = _req("C1", 300)
    record(log, "order_request", r)
    oms.create_order(r)
    await send_with_confirm(gw, oms, r)
    await engine.join()
    ex.set_market(SYM, 10.0, ask=10.01)
    await engine.join()
    crashed = rebuild_oms(log)
    report = await recover_from_exchange(crashed, gw, event_log=log)
    await engine.stop()
    second = rebuild_oms(log)
    assert report.trades_applied == 1
    assert second.orders["C1"].status is Status.ALL_TRADED
    assert second.positions.to_volume_map() == crashed.positions.to_volume_map() == {f"{SYM}|LONG": 300.0}


async def test_unknown_send_pauses_symbol() -> None:
    ex = MockExchange()
    system = TradingSystem(ex, timer_interval=None, order_timeout=0.05)
    await system.start()
    await system.gateway.subscribe(SYM)
    ex.set_market(SYM, 10.0)
    await system.engine.join()

    async def broken(_coid: str) -> Any:
        raise ConnectionError("查询失败")

    system.gateway.query_order = broken  # type: ignore[method-assign, assignment]
    ex.inject("lost_response")
    first = await system.send_order(system.new_request(SYM, Direction.LONG, 10.01, 100))
    second = await system.send_order(system.new_request(SYM, Direction.LONG, 10.01, 100))
    await system.stop()
    assert first.outcome == "unknown"
    assert second.outcome == "risk_rejected"
    assert "symbol_halt" in second.detail


async def test_engine_isolates_handler_errors() -> None:
    engine = EventEngine(timer_interval=None)
    got: list[Any] = []

    def bad(_event: Any) -> None:
        raise ValueError("boom")

    engine.register("tick", bad)
    engine.register("tick", lambda e: got.append(e.data))
    engine.register("error", lambda _e: got.append("error"))
    engine.start()
    engine.put("tick", 1)
    await engine.join()
    await engine.join()
    await engine.stop()
    assert 1 in got
    assert "error" in got
    assert len(engine.errors) == 1


async def test_engine_threadsafe_put() -> None:
    engine = EventEngine(timer_interval=None)
    got: list[int] = []
    engine.register("tick", lambda e: got.append(e.data))
    engine.start()

    def _producer() -> None:
        for i in range(50):
            engine.put_threadsafe("tick", i)

    t = threading.Thread(target=_producer)
    t.start()
    t.join()
    await asyncio.sleep(0.05)
    await engine.join()
    await engine.stop()
    assert got == list(range(50))

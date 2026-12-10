"""模拟交易所与 PaperGateway 测试（迁移自 mini_trader/tests/test_exchange.py + T3/T7）。"""

from datetime import date

import pytest

from alphapilot.quant.rules.costs import CostModel
from alphapilot.trading import (
    Direction,
    DuplicateOrderError,
    EventEngine,
    ExchangeDisconnected,
    ExchangeTimeout,
    MockExchange,
    Offset,
    OrderRequest,
    PaperGateway,
    PaperState,
    Status,
)

FUT = "rb2501.SHFE"
DCE = "m2501.DCE"


def req(  # noqa: PLR0917
    coid: str,
    direction: Direction = Direction.LONG,
    price: float = 10.0,
    volume: float = 100,
    symbol: str = "600000.SSE",
    offset: Offset = Offset.NONE,
) -> OrderRequest:
    return OrderRequest(symbol, direction, price, volume, offset, coid)


def test_partial_fill_by_depth() -> None:
    ex = MockExchange()
    ex.set_market("600000.SSE", 10.0, ask=10.01, ask_volume=200)
    ack = ex.submit(req("C1", price=10.01, volume=500))
    assert ack.status is Status.PART_TRADED
    assert ack.traded == 200
    ex.set_market("600000.SSE", 10.0, ask=10.01, ask_volume=1000)
    q = ex.query_order("C1")
    assert q is not None
    assert q.status is Status.ALL_TRADED


def test_cancel_race_after_fill() -> None:
    ex = MockExchange()
    events: list[str] = []
    ex.add_listener(lambda k, _d: events.append(k))
    ex.set_market("600000.SSE", 10.0)
    ex.submit(req("C1", price=10.01))
    assert ex.cancel("C1") is False
    assert "cancel_reject" in events


def test_limit_and_funds_rejects() -> None:
    ex = MockExchange(initial_cash=1000)
    ex.set_market("600000.SSE", 10.0, limit_up=11.0, limit_down=9.0)
    assert "涨停" in ex.submit(req("C1", price=11.5)).reason
    assert "资金不足" in ex.submit(req("C2", price=10.0, volume=200)).reason
    assert "整数倍" in ex.submit(req("C3", price=10.0, volume=50)).reason


def test_shfe_close_today_vs_yesterday() -> None:
    ex = MockExchange()
    ex.set_market(FUT, 3500)
    ex.submit(req("O1", price=3501, volume=2, symbol=FUT, offset=Offset.OPEN))
    ex.settle()
    ex.set_market(FUT, 3500)
    ex.submit(req("O2", price=3501, volume=1, symbol=FUT, offset=Offset.OPEN))
    p = ex.positions.get(FUT, Direction.LONG)
    assert (p.volume, p.yd_volume, p.td_volume) == (3, 2, 1)
    bad = ex.submit(req("C1", Direction.SHORT, 3499, 2, FUT, Offset.CLOSE_TODAY))
    assert bad.status is Status.REJECTED
    ok = ex.submit(req("C2", Direction.SHORT, 3499, 1, FUT, Offset.CLOSE_TODAY))
    assert ok.status is Status.ALL_TRADED
    assert (p.volume, p.yd_volume) == (2, 2)
    ex.submit(req("C3", Direction.SHORT, 3499, 2, FUT, Offset.CLOSE_YESTERDAY))
    assert p.volume == 0


def test_non_shfe_close_uses_yesterday_first() -> None:
    ex = MockExchange()
    ex.set_market(DCE, 3000)
    ex.submit(req("O1", price=3001, volume=1, symbol=DCE, offset=Offset.OPEN))
    ex.settle()
    ex.set_market(DCE, 3000)
    ex.submit(req("O2", price=3001, volume=1, symbol=DCE, offset=Offset.OPEN))
    ex.submit(req("C1", Direction.SHORT, 2999, 1, DCE, Offset.CLOSE))
    p = ex.positions.get(DCE, Direction.LONG)
    assert (p.volume, p.yd_volume) == (1, 0)


def test_futures_requires_offset() -> None:
    ex = MockExchange()
    ex.set_market(FUT, 3500)
    assert "开平" in ex.submit(req("O1", price=3501, volume=1, symbol=FUT)).reason


def test_lost_request_vs_lost_response() -> None:
    ex = MockExchange()
    ex.set_market("600000.SSE", 10.0)
    ex.inject("lost_request")
    with pytest.raises(ExchangeTimeout):
        ex.submit(req("C1"))
    assert ex.query_order("C1") is None
    ex.inject("lost_response")
    with pytest.raises(ExchangeTimeout):
        ex.submit(req("C2", price=10.01))
    q = ex.query_order("C2")
    assert q is not None
    assert q.status is Status.ALL_TRADED


def test_duplicate_coid_rejected_by_exchange() -> None:
    ex = MockExchange()
    ex.set_market("600000.SSE", 10.0)
    ex.submit(req("C1"))
    with pytest.raises(DuplicateOrderError):
        ex.submit(req("C1"))


def test_disconnect_drops_reports_but_keeps_matching() -> None:
    ex = MockExchange()
    got: list[str] = []
    ex.add_listener(lambda k, _d: got.append(k))
    ex.set_market("600000.SSE", 10.0, ask=10.05)
    ex.submit(req("C1", price=10.02))
    got.clear()
    ex.disconnect()
    with pytest.raises(ExchangeDisconnected):
        ex.submit(req("C2"))
    ex.set_market("600000.SSE", 10.0, ask=10.01)
    assert got == []
    assert ex.dropped_reports >= 2
    ex.reconnect(replay=True)
    assert "trade" in got
    q = ex.query_order("C1")
    assert q is not None
    assert q.status is Status.ALL_TRADED


async def test_paper_gateway_uses_full_cost_model_and_persists_state() -> None:
    engine = EventEngine(timer_interval=None)
    cost = CostModel()
    state = PaperState(account_id="PAPER-1", trade_date=date(2024, 6, 28), cash=100_000.0)
    gw = PaperGateway(engine, state, cost=cost)
    await gw.connect()
    gw.open_day({"600000": {"open": 10.0, "limit_up": 11.0, "limit_down": 9.0, "depth": 10000.0}})
    await gw.send_order(req("P1", price=10.02, volume=100))
    next_state = gw.close_day()
    # 成交价 = ask = 10.01，金额 1001，最低佣金 5 元 + 过户费 0.01001
    expected_fee = cost.total(1001.0, is_sell=False, as_of=date(2024, 6, 28))
    assert next_state.cash == pytest.approx(100_000.0 - 1001.0 - expected_fee)
    assert len(next_state.positions) == 1
    assert next_state.positions[0].yd_volume == 100
    await gw.close()

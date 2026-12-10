"""订单状态机、成交去重与持仓推导测试（迁移自 mini_trader/tests/test_oms.py）。"""

import pytest

from alphapilot.trading import (
    OMS,
    Direction,
    InvalidTransition,
    MockExchange,
    Offset,
    OrderData,
    OrderRequest,
    OverfillError,
    Status,
    TradeData,
    check_transition,
)

SYM = "600000.SSE"


def make_order(  # noqa: PLR0917
    coid: str = "C1",
    volume: float = 500,
    direction: Direction = Direction.LONG,
    symbol: str = SYM,
    offset: Offset = Offset.NONE,
    price: float = 10.0,
) -> OrderRequest:
    return OrderRequest(symbol, direction, price, volume, offset, coid)


def report(  # noqa: PLR0917
    coid: str,
    status: Status,
    volume: float = 500,
    traded: float = 0,
    symbol: str = SYM,
    direction: Direction = Direction.LONG,
) -> OrderData:
    return OrderData(coid, symbol, direction, 10.0, volume, traded=traded, status=status, exchange_order_id="EX1")


def trade(  # noqa: PLR0917
    tid: str,
    coid: str = "C1",
    volume: float = 100,
    price: float = 10.0,
    direction: Direction = Direction.LONG,
    symbol: str = SYM,
    offset: Offset = Offset.NONE,
) -> TradeData:
    return TradeData(tid, coid, symbol, direction, price, volume, offset)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (Status.SUBMITTING, Status.NOT_TRADED),
        (Status.SUBMITTING, Status.REJECTED),
        (Status.NOT_TRADED, Status.PART_TRADED),
        (Status.PART_TRADED, Status.PART_TRADED),
        (Status.PART_TRADED, Status.CANCELLED),
        (Status.NOT_TRADED, Status.ALL_TRADED),
    ],
)
def test_legal_transitions(old: Status, new: Status) -> None:
    check_transition(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (Status.ALL_TRADED, Status.CANCELLED),
        (Status.CANCELLED, Status.NOT_TRADED),
        (Status.REJECTED, Status.NOT_TRADED),
        (Status.PART_TRADED, Status.NOT_TRADED),
        (Status.NOT_TRADED, Status.SUBMITTING),
        (Status.NOT_TRADED, Status.REJECTED),
    ],
)
def test_illegal_transitions_raise(old: Status, new: Status) -> None:
    with pytest.raises(InvalidTransition):
        check_transition(old, new)


def test_partial_fill_then_cancel_keeps_traded() -> None:
    oms = OMS()
    oms.create_order(make_order())
    oms.on_order(report("C1", Status.NOT_TRADED))
    oms.on_trade(trade("T1", volume=200))
    assert oms.orders["C1"].status is Status.PART_TRADED
    oms.on_order(report("C1", Status.CANCELLED, traded=200))
    o = oms.orders["C1"]
    assert o.status is Status.CANCELLED
    assert o.traded == 200
    assert oms.positions.get(SYM).volume == 200


def test_duplicate_trade_is_ignored() -> None:
    oms = OMS()
    oms.create_order(make_order())
    assert oms.on_trade(trade("T1", volume=200)) is True
    assert oms.on_trade(trade("T1", volume=200)) is False
    assert oms.positions.get(SYM).volume == 200
    assert oms.stats["duplicate_trades"] == 1


def test_trade_before_ack_and_stale_report() -> None:
    oms = OMS()
    oms.create_order(make_order())
    oms.on_trade(trade("T1", volume=500))
    assert oms.orders["C1"].status is Status.ALL_TRADED
    assert oms.on_order(report("C1", Status.NOT_TRADED)) is False
    assert oms.orders["C1"].status is Status.ALL_TRADED
    assert oms.stats["stale_reports"] == 1


def test_late_trade_after_cancel_updates_position_not_status() -> None:
    oms = OMS()
    oms.create_order(make_order())
    oms.on_order(report("C1", Status.NOT_TRADED))
    oms.on_order(report("C1", Status.CANCELLED))
    oms.on_trade(trade("T9", volume=100))
    assert oms.orders["C1"].status is Status.CANCELLED
    assert oms.orders["C1"].traded == 100
    assert oms.positions.get(SYM).volume == 100
    assert oms.stats["late_trades"] == 1


def test_overfill_raises() -> None:
    oms = OMS()
    oms.create_order(make_order(volume=100))
    oms.on_trade(trade("T1", volume=100))
    with pytest.raises(OverfillError):
        oms.on_trade(trade("T2", volume=100))


def test_illegal_report_is_recorded_as_anomaly() -> None:
    seen: list[str] = []
    oms = OMS(on_anomaly=seen.append)
    oms.create_order(make_order())
    oms.on_order(report("C1", Status.NOT_TRADED))
    oms.on_order(report("C1", Status.REJECTED))
    assert oms.orders["C1"].status is Status.NOT_TRADED
    assert seen
    assert "非法状态转换" in seen[0]


def test_duplicate_client_order_id_rejected_locally() -> None:
    oms = OMS()
    oms.create_order(make_order())
    with pytest.raises(ValueError, match="重复"):
        oms.create_order(make_order())


def test_t_plus_one_and_freeze() -> None:
    ex = MockExchange()
    oms = OMS()

    def _listener(kind: str, data: object) -> None:
        if kind == "order":
            oms.on_order(data)  # type: ignore[arg-type]
        elif kind == "trade":
            oms.on_trade(data)  # type: ignore[arg-type]

    ex.add_listener(_listener)
    ex.set_market(SYM, 10.0)
    oms.create_order(make_order("B1", volume=1000, price=10.01))
    ex.submit(make_order("B1", volume=1000, price=10.01))
    assert oms.positions.get(SYM).volume == 1000
    assert oms.positions.available(SYM) == 0
    sell = OrderRequest(SYM, Direction.SHORT, 9.0, 100, client_order_id="S1")
    assert ex.submit(sell).status is Status.REJECTED
    ex.settle()
    oms.positions.settle()
    assert oms.positions.available(SYM) == 1000
    oms.create_order(OrderRequest(SYM, Direction.SHORT, 20.0, 300, client_order_id="S2"))
    assert oms.positions.available(SYM) == 700
    oms.on_order(report("S2", Status.CANCELLED, volume=300, direction=Direction.SHORT))
    assert oms.positions.available(SYM) == 1000


def test_position_average_cost_and_pnl() -> None:
    oms = OMS()
    sym = "rb2501.SHFE"
    for coid, d, off, px, v in [
        ("O1", Direction.LONG, Offset.OPEN, 3500, 2),
        ("O2", Direction.LONG, Offset.OPEN, 3520, 2),
    ]:
        oms.create_order(OrderRequest(sym, d, px, v, off, coid))
        oms.on_trade(TradeData("T" + coid, coid, sym, d, px, v, off))
    p = oms.positions.get(sym, Direction.LONG)
    assert p.volume == 4
    assert p.price == pytest.approx(3510)

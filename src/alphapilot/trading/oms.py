"""OMS 与订单状态机（迁移自 mini_trader/oms.py，支持 Clock 注入 T2）。"""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable
from dataclasses import replace

from alphapilot.core.clock import Clock, SystemClock
from alphapilot.trading.contracts import ContractRegistry
from alphapilot.trading.models import TERMINAL_STATUSES, OrderData, OrderRequest, Status, TradeData
from alphapilot.trading.positions import PositionBook, position_side

ALLOWED_TRANSITIONS: dict[Status, frozenset[Status]] = {
    Status.SUBMITTING: frozenset(
        {Status.NOT_TRADED, Status.PART_TRADED, Status.ALL_TRADED, Status.CANCELLED, Status.REJECTED}
    ),
    Status.NOT_TRADED: frozenset({Status.PART_TRADED, Status.ALL_TRADED, Status.CANCELLED}),
    Status.PART_TRADED: frozenset({Status.PART_TRADED, Status.ALL_TRADED, Status.CANCELLED}),
    Status.ALL_TRADED: frozenset(),
    Status.CANCELLED: frozenset(),
    Status.REJECTED: frozenset(),
}

_STATUS_RANK: dict[Status, int] = {Status.SUBMITTING: 0, Status.NOT_TRADED: 1, Status.PART_TRADED: 2}


class InvalidTransition(Exception):
    """非法订单状态转换。"""


class OverfillError(Exception):
    """成交量超过委托量。"""


def check_transition(old: Status, new: Status) -> None:
    if new not in ALLOWED_TRANSITIONS[old]:
        raise InvalidTransition(f"非法状态转换 {old.name} -> {new.name}")


def _rank(status: Status) -> int:
    return _STATUS_RANK.get(status, 3)


class OrderIdGenerator:
    """策略前缀 + 启动时间戳 + 自增序号。"""

    def __init__(self, prefix: str = "S1", boot: int | None = None) -> None:
        self.prefix = prefix
        self.boot = int(time.time()) if boot is None else boot
        self._seq = itertools.count(1)

    def next(self) -> str:
        return f"{self.prefix}-{self.boot}-{next(self._seq):04d}"


class OMS:
    """订单管理系统：维护状态机、按 trade_id 去重并由成交推导持仓。"""

    def __init__(
        self,
        on_anomaly: Callable[[str], None] | None = None,
        *,
        clock: Clock | None = None,
        contracts: ContractRegistry | None = None,
    ) -> None:
        self._clock = clock if clock is not None else SystemClock()
        self._contracts = contracts
        self.orders: dict[str, OrderData] = {}
        self.exid_to_coid: dict[str, str] = {}
        self.trades: list[TradeData] = []
        self.seen_trade_ids: set[str] = set()
        self.positions = PositionBook(contracts=contracts)
        self.cancel_pending: set[str] = set()
        self.unknown_orders: set[str] = set()
        self.orphans: set[str] = set()
        self.anomalies: list[str] = []
        self._frozen: dict[str, float] = {}
        self.stats: dict[str, int] = {"duplicate_trades": 0, "stale_reports": 0, "late_trades": 0}
        self._on_anomaly = on_anomaly

    def _anomaly(self, msg: str) -> None:
        self.anomalies.append(msg)
        if self._on_anomaly:
            self._on_anomaly(msg)

    def _set_status(self, order: OrderData, new: Status) -> None:
        if new == order.status:
            return
        check_transition(order.status, new)
        order.status = new
        order.updated_at = self._clock.now_utc()
        if new in TERMINAL_STATUSES:
            self.cancel_pending.discard(order.client_order_id)
            self.unknown_orders.discard(order.client_order_id)
        if new in (Status.CANCELLED, Status.REJECTED):
            self._release(order, self._frozen.get(order.client_order_id, 0.0))

    def _release(self, order: OrderData, volume: float) -> None:
        left = self._frozen.get(order.client_order_id, 0.0)
        vol = min(volume, left)
        if vol <= 0:
            return
        pos_dir, _ = position_side(order.symbol, order.direction, order.offset, contracts=self._contracts)
        self.positions.unfreeze(order.symbol, pos_dir, vol)
        self._frozen[order.client_order_id] = left - vol

    def create_order(self, req: OrderRequest) -> OrderData:
        if not req.client_order_id:
            raise ValueError("下单前必须先生成 client_order_id")
        if req.client_order_id in self.orders:
            raise ValueError(f"client_order_id 重复：{req.client_order_id}")
        now = self._clock.now_utc()
        order = OrderData(
            client_order_id=req.client_order_id,
            symbol=req.symbol,
            direction=req.direction,
            price=req.price,
            volume=req.volume,
            offset=req.offset,
            strategy=req.strategy,
            created_at=now,
            updated_at=now,
        )
        self.orders[order.client_order_id] = order
        pos_dir, closing = position_side(req.symbol, req.direction, req.offset, contracts=self._contracts)
        if closing:
            self.positions.freeze(req.symbol, pos_dir, req.volume)
            self._frozen[req.client_order_id] = req.volume
        return order

    def request_cancel(self, client_order_id: str) -> bool:
        order = self.orders.get(client_order_id)
        if order is None or not order.is_active:
            return False
        self.cancel_pending.add(client_order_id)
        return True

    def mark_unknown(self, client_order_id: str) -> None:
        self.unknown_orders.add(client_order_id)
        self._anomaly(f"订单 {client_order_id} 状态未知（超时且查询失败），需暂停该标的并告警")

    def mark_not_sent(self, client_order_id: str, reason: str) -> None:
        order = self.orders[client_order_id]
        order.reason = reason
        self._set_status(order, Status.REJECTED)

    def mark_missing(self, client_order_id: str, reason: str) -> None:
        order = self.orders[client_order_id]
        order.reason = reason
        self._set_status(order, Status.REJECTED if order.status is Status.SUBMITTING else Status.CANCELLED)

    def on_order(self, report: OrderData) -> bool:
        coid = report.client_order_id
        order = self.orders.get(coid)
        if order is None:
            self.adopt(report)
            return True
        if report.exchange_order_id:
            order.exchange_order_id = report.exchange_order_id
            self.exid_to_coid[report.exchange_order_id] = coid
        if report.reason:
            order.reason = report.reason
        if report.status == order.status:
            return False
        if order.status in TERMINAL_STATUSES:
            if report.status in TERMINAL_STATUSES:
                self._anomaly(f"订单 {coid} 终态冲突：本地 {order.status.name}，回报 {report.status.name}")
            else:
                self.stats["stale_reports"] += 1
            return False
        if _rank(report.status) < _rank(order.status):
            self.stats["stale_reports"] += 1
            return False
        try:
            self._set_status(order, report.status)
        except InvalidTransition as exc:
            self._anomaly(f"订单 {coid}：{exc}")
            return False
        return True

    def on_trade(self, trade: TradeData) -> bool:
        if trade.trade_id in self.seen_trade_ids:
            self.stats["duplicate_trades"] += 1
            return False
        self.seen_trade_ids.add(trade.trade_id)
        self.trades.append(trade)
        self.positions.on_trade(trade)

        order = self.orders.get(trade.client_order_id)
        if order is None:
            self._anomaly(f"成交 {trade.trade_id} 对应未知订单 {trade.client_order_id}")
            return True
        order.traded += trade.volume
        self._release(order, trade.volume)
        order.updated_at = self._clock.now_utc()
        if order.traded > order.volume + 1e-9:
            self._anomaly(f"订单 {order.client_order_id} 成交量 {order.traded} 超过委托量 {order.volume}")
            raise OverfillError(order.client_order_id)
        if order.status in TERMINAL_STATUSES:
            if order.status is not Status.ALL_TRADED:
                self.stats["late_trades"] += 1
            return True
        filled = abs(order.traded - order.volume) < 1e-9
        self._set_status(order, Status.ALL_TRADED if filled else Status.PART_TRADED)
        return True

    def on_cancel_reject(self, client_order_id: str, reason: str) -> None:
        self.cancel_pending.discard(client_order_id)
        order = self.orders.get(client_order_id)
        if order is not None:
            order.reason = f"撤单失败：{reason}"

    def adopt(self, report: OrderData) -> OrderData:
        order = replace(report)
        order.traded = sum(t.volume for t in self.trades if t.client_order_id == order.client_order_id)
        self.orders[order.client_order_id] = order
        if order.exchange_order_id:
            self.exid_to_coid[order.exchange_order_id] = order.client_order_id
        self.orphans.add(order.client_order_id)
        self._anomaly(f"发现本地无记录的订单 {order.client_order_id}（{order.status.name}），已收编")
        return order

    def get_order(self, client_order_id: str) -> OrderData | None:
        return self.orders.get(client_order_id)

    def find_by_exchange_id(self, exchange_order_id: str) -> OrderData | None:
        coid = self.exid_to_coid.get(exchange_order_id)
        return self.orders.get(coid) if coid else None

    def active_orders(self, symbol: str | None = None) -> list[OrderData]:
        return [o for o in self.orders.values() if o.is_active and (symbol is None or o.symbol == symbol)]

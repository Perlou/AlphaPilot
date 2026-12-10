"""迷你交易系统装配器 TradingSystem（迁移自 mini_trader/system.py）。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

from alphapilot.core.clock import Clock
from alphapilot.trading.contracts import ContractRegistry
from alphapilot.trading.engine import EventEngine
from alphapilot.trading.events import EVENT_CANCEL_REJECT, EVENT_ORDER, EVENT_TICK, EVENT_TIMER, EVENT_TRADE, Event
from alphapilot.trading.gateway import BaseGateway, MockGateway
from alphapilot.trading.gateways.mock_exchange import MockExchange
from alphapilot.trading.models import AccountData, Direction, Offset, OrderRequest
from alphapilot.trading.oms import OMS, OrderIdGenerator
from alphapilot.trading.persistence import EventLog, record
from alphapilot.trading.recovery import SendResult, send_with_confirm
from alphapilot.trading.risk import RiskConfig, RiskEngine, RiskState


class TradingSystem:
    """事件引擎 + 网关 + 风控 + OMS 装配体。"""

    def __init__(
        self,
        exchange: MockExchange | None = None,
        risk_config: RiskConfig | None = None,
        *,
        gateway: BaseGateway | None = None,
        engine: EventEngine | None = None,
        prefix: str = "S1",
        timer_interval: float | None = 0.5,
        order_timeout: float = 1.0,
        gateway_kwargs: dict[str, Any] | None = None,
        event_log: EventLog | None = None,
        log: Callable[[str], None] | None = None,
        risk_state: RiskState | None = None,
        contracts: ContractRegistry | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.engine = engine if engine is not None else EventEngine(timer_interval)
        if gateway is not None:
            self.gateway: BaseGateway = gateway
        elif exchange is not None:
            self.gateway = MockGateway(self.engine, exchange, **(gateway_kwargs or {}))
        else:
            raise ValueError("必须提供 exchange 或 gateway")

        self.risk = RiskEngine(risk_config, initial_state=risk_state, contracts=contracts)
        self.oms = OMS(clock=clock, contracts=contracts)
        self.ids = OrderIdGenerator(prefix)
        self.account: AccountData | None = None
        self.order_timeout = order_timeout
        self.event_log = event_log
        self.log = log or (lambda _msg: None)
        self._tasks: set[asyncio.Task[Any]] = set()

        self.risk.halt_listeners.append(self._on_halt)
        self.engine.register(EVENT_TICK, self._on_tick)
        self.engine.register(EVENT_ORDER, self._on_order)
        self.engine.register(EVENT_TRADE, self._on_trade)
        self.engine.register(EVENT_CANCEL_REJECT, self._on_cancel_reject)
        self.engine.register(EVENT_TIMER, self._on_timer)

    def _on_tick(self, event: Event) -> None:
        self.risk.update_tick(event.data)

    def _on_order(self, event: Event) -> None:
        if self.event_log is not None:
            record(self.event_log, "order", event.data)
        self.oms.on_order(event.data)
        self.risk.on_order_update(event.data)

    def _on_trade(self, event: Event) -> None:
        if self.event_log is not None:
            record(self.event_log, "trade", event.data)
        self.oms.on_trade(event.data)

    def _on_cancel_reject(self, event: Event) -> None:
        self.oms.on_cancel_reject(event.data["client_order_id"], event.data["reason"])

    async def _on_timer(self, _event: Event) -> None:
        with contextlib.suppress(ConnectionError):
            self.account = await self.gateway.query_account()

    def _on_halt(self, reason: str) -> None:
        self.log(f"Kill Switch 触发：{reason} → 撤销全部挂单")
        task = asyncio.get_running_loop().create_task(self.cancel_all())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def start(self) -> None:
        self.engine.start()
        await self.gateway.connect()
        self.account = await self.gateway.query_account()

    async def stop(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.engine.join()
        await self.engine.stop()
        await self.gateway.close()

    def new_request(  # noqa: PLR0917
        self,
        symbol: str,
        direction: Direction,
        price: float,
        volume: float,
        offset: Offset = Offset.NONE,
        client_order_id: str = "",
    ) -> OrderRequest:
        coid = client_order_id or self.ids.next()
        return OrderRequest(symbol, direction, price, volume, offset, coid)

    async def send_order(self, req: OrderRequest) -> SendResult:
        if not req.client_order_id:
            req.client_order_id = self.ids.next()
        check = self.risk.check_order(req, self.account, self.oms.positions)
        if not check.ok:
            return SendResult(req.client_order_id, "risk_rejected", 0, f"[{check.rule}] {check.reason}")
        self.oms.create_order(req)
        if self.event_log is not None:
            record(self.event_log, "order_request", req)
        result = await send_with_confirm(self.gateway, self.oms, req, self.order_timeout, log=self.log)
        if result.outcome == "unknown":
            self.risk.halt_symbol(req.symbol, f"订单 {req.client_order_id} 状态未知")
        return result

    async def cancel_all(self) -> int:
        count = 0
        for order in self.oms.active_orders():
            if self.oms.request_cancel(order.client_order_id):
                try:
                    count += int(await self.gateway.cancel_order(order.client_order_id))
                except Exception as exc:
                    self.log(f"撤单失败 {order.client_order_id}：{exc!r}")
        return count

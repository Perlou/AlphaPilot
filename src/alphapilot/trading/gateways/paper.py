"""默认模拟盘网关 PaperGateway 与跨日状态 PaperState（T3/T4/T7，quant-core.md §13.3）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

from alphapilot.core.clock import Clock, SystemClock
from alphapilot.quant.rules.costs import CostModel
from alphapilot.trading.contracts import ContractRegistry, to_exchange_symbol
from alphapilot.trading.engine import EventEngine
from alphapilot.trading.gateway import MockGateway
from alphapilot.trading.gateways.mock_exchange import MockExchange
from alphapilot.trading.models import Direction, PositionData, TradeData
from alphapilot.trading.risk import RiskState


@dataclass
class PaperState:
    """模拟盘跨日状态快照（现金、昨仓持仓与 Kill-Switch 状态，T4/T7）。"""

    account_id: str
    trade_date: date
    cash: float
    positions: list[PositionData] = field(default_factory=list)
    risk: RiskState = field(default_factory=RiskState)


class PaperGateway(MockGateway):
    """默认模拟盘网关：包装 MockExchange，注入真实 CostModel（T3）并支持跨日状态恢复与日终结算。"""

    def __init__(
        self,
        event_engine: EventEngine,
        state: PaperState,
        *,
        cost: CostModel | None = None,
        contracts: ContractRegistry | None = None,
        clock: Clock | None = None,
        name: str = "PAPER",
    ) -> None:
        self.state = state
        self.cost = cost or CostModel()
        self.contracts = contracts or ContractRegistry()
        self.clock = clock or SystemClock()

        def _fee_fn(trade: TradeData) -> float:
            notional = trade.price * trade.volume
            return self.cost.total(notional, is_sell=(trade.direction is Direction.SHORT), as_of=self.state.trade_date)

        exchange = MockExchange(
            initial_cash=state.cash,
            account_id=state.account_id,
            commission_rate=self.cost.commission_rate + self.cost.transfer_fee_rate,
            min_commission=self.cost.min_commission,
            clock=self.clock.now_utc,
            fee_fn=_fee_fn,
            contracts=self.contracts,
        )
        exchange.positions.load(state.positions)
        super().__init__(event_engine, exchange, name=name)

    def open_day(self, market: Mapping[str, object]) -> None:
        """写入当日开盘盘口（支持 MarketSnapshot 或 dict）。"""
        for raw_sym, snap in market.items():
            sym = to_exchange_symbol(raw_sym)
            if isinstance(snap, Mapping):
                suspended = bool(snap.get("suspended", False))
                open_px = float(snap.get("open", 0.0))
                depth = float(snap.get("depth", 1e9))
                lim_up = float(snap.get("limit_up", 0.0))
                lim_dn = float(snap.get("limit_down", 0.0))
            else:
                suspended = bool(getattr(snap, "suspended", False))
                open_px = float(getattr(snap, "open", 0.0))
                depth = float(getattr(snap, "depth", 1e9))
                lim_up = float(getattr(snap, "limit_up", 0.0))
                lim_dn = float(getattr(snap, "limit_down", 0.0))
            if not suspended and open_px > 0.0:
                self.exchange.set_market(
                    sym,
                    open_px,
                    bid_volume=depth,
                    ask_volume=depth,
                    limit_up=lim_up,
                    limit_down=lim_dn,
                )

    def close_day(self, risk_state: RiskState | None = None) -> PaperState:
        """日终结算：撤销未成交挂单、今仓转昨仓并返回新的 PaperState。"""
        self.exchange.settle()
        return PaperState(
            account_id=self.state.account_id,
            trade_date=self.state.trade_date,
            cash=float(self.exchange.account.balance),
            positions=self.exchange.query_positions(),
            risk=risk_state if risk_state is not None else self.state.risk,
        )

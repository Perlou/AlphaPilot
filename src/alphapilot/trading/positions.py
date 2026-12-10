"""持仓簿：仅由成交累计，支持 A 股 T+1 与期货今/昨仓（迁移自 mini_trader/positions.py）。"""

from __future__ import annotations

from alphapilot.trading.contracts import ContractRegistry, get_spec
from alphapilot.trading.models import (
    Direction,
    Market,
    Offset,
    OrderRequest,
    PositionData,
    TradeData,
    opposite,
)


def position_side(
    symbol: str,
    direction: Direction,
    offset: Offset,
    contracts: ContractRegistry | None = None,
) -> tuple[Direction, bool]:
    """返回 (受影响的持仓方向, 是否减仓)。"""
    spec = get_spec(symbol, registry=contracts)
    if spec.market is Market.FUTURES:
        if offset is Offset.OPEN:
            return direction, False
        return opposite(direction), True
    return Direction.LONG, direction is Direction.SHORT


def is_closing(req: OrderRequest, contracts: ContractRegistry | None = None) -> bool:
    return position_side(req.symbol, req.direction, req.offset, contracts=contracts)[1]


class PositionBook:
    """持仓账簿（OMS 本地视图与 MockExchange 共享同一记账逻辑）。"""

    def __init__(self, contracts: ContractRegistry | None = None) -> None:
        self._contracts = contracts
        self._positions: dict[tuple[str, Direction], PositionData] = {}

    def get(self, symbol: str, direction: Direction = Direction.LONG) -> PositionData:
        key = (symbol, direction)
        if key not in self._positions:
            self._positions[key] = PositionData(symbol, direction)
        return self._positions[key]

    def all(self) -> list[PositionData]:
        return [p for p in self._positions.values() if p.volume != 0 or p.frozen != 0]

    def to_volume_map(self) -> dict[str, float]:
        return {f"{p.symbol}|{p.direction.name}": p.volume for p in self.all() if p.volume != 0}

    def load(self, positions: list[PositionData]) -> None:
        self._positions = {
            (p.symbol, p.direction): PositionData(
                p.symbol, p.direction, p.volume, p.yd_volume, p.frozen, p.price, p.realized_pnl
            )
            for p in positions
        }

    def available(self, symbol: str, direction: Direction = Direction.LONG) -> float:
        p = self.get(symbol, direction)
        return p.yd_volume - p.frozen

    def closable(self, symbol: str, pos_direction: Direction, offset: Offset) -> float:
        p = self.get(symbol, pos_direction)
        spec = get_spec(symbol, registry=self._contracts)
        free = p.volume - p.frozen
        if spec.explicit_close and offset is Offset.CLOSE_TODAY:
            return min(p.td_volume, free)
        if spec.explicit_close:
            return min(p.yd_volume, free)
        return free

    def freeze(self, symbol: str, direction: Direction, volume: float) -> None:
        self.get(symbol, direction).frozen += volume

    def unfreeze(self, symbol: str, direction: Direction, volume: float) -> None:
        p = self.get(symbol, direction)
        p.frozen = max(p.frozen - volume, 0.0)

    def on_trade(self, trade: TradeData) -> float:
        spec = get_spec(trade.symbol, registry=self._contracts)
        pos_direction, closing = position_side(trade.symbol, trade.direction, trade.offset, contracts=self._contracts)
        p = self.get(trade.symbol, pos_direction)

        if not closing:
            total = p.volume + trade.volume
            p.price = (p.volume * p.price + trade.volume * trade.price) / total
            p.volume = total
            if not spec.t_plus_one and spec.market is not Market.FUTURES:
                p.yd_volume += trade.volume
            return 0.0

        if spec.explicit_close and trade.offset is Offset.CLOSE_TODAY:
            from_yd = 0.0
        elif spec.explicit_close:
            from_yd = trade.volume
        else:
            from_yd = min(trade.volume, p.yd_volume)
        sign = 1.0 if pos_direction is Direction.LONG else -1.0
        pnl = sign * (trade.price - p.price) * trade.volume * spec.size
        p.volume -= trade.volume
        p.yd_volume = max(p.yd_volume - from_yd, 0.0)
        p.realized_pnl += pnl
        if p.volume == 0:
            p.price = 0.0
        return pnl

    def settle(self) -> None:
        for p in self._positions.values():
            p.yd_volume = p.volume
            p.frozen = 0.0

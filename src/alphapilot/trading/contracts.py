"""合约规格与实例级注册表（T1：替代全局 _registry，支持科创板与北交所步长规则）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from alphapilot.quant.rules.board import board_rule, exchange_of
from alphapilot.trading.models import Market, market_of, split_symbol

_FUTURES_MULTIPLIER: dict[str, float] = {
    "rb": 10.0,
    "cu": 5.0,
    "au": 1000.0,
    "sc": 1000.0,
    "i": 100.0,
    "m": 10.0,
    "IF": 300.0,
}
_EXPLICIT_CLOSE_EXCHANGES: frozenset[str] = frozenset({"SHFE", "INE"})
DEMO_MARGIN_RATIO: float = 0.12


@dataclass(frozen=True)
class ContractSpec:
    """合约规格：乘数、最小变动价位、买入步长、保证金比例与 T+1。"""

    symbol: str
    market: Market
    size: float = 1.0
    price_tick: float = 0.01
    lot_size: float = 1.0
    margin_ratio: float = 1.0
    t_plus_one: bool = False
    explicit_close: bool = False


class ContractRegistry:
    """实例化合约注册表（避免全局可变状态，K9/T1）。"""

    def __init__(self) -> None:
        self._specs: dict[str, ContractSpec] = {}

    def register(self, spec: ContractSpec) -> None:
        self._specs[spec.symbol] = spec

    def get(self, symbol: str) -> ContractSpec:
        if symbol in self._specs:
            return self._specs[symbol]
        market = market_of(symbol)
        code, exchange = split_symbol(symbol)
        if market is Market.STOCK:
            rule = board_rule(code)
            return ContractSpec(symbol, market, lot_size=float(rule.step), t_plus_one=True)
        if market is Market.FUTURES:
            m = re.match(r"[A-Za-z]+", code)
            product = m.group() if m is not None else code
            return ContractSpec(
                symbol,
                market,
                size=_FUTURES_MULTIPLIER.get(product, 10.0),
                price_tick=1.0,
                margin_ratio=DEMO_MARGIN_RATIO,
                explicit_close=exchange in _EXPLICIT_CLOSE_EXCHANGES,
            )
        return ContractSpec(symbol, market, lot_size=0.0001)

    def required_funds(self, symbol: str, price: float, volume: float) -> float:
        spec = self.get(symbol)
        return price * volume * spec.size * spec.margin_ratio


def to_exchange_symbol(code: str) -> str:
    """6 位股票代码 → 统一交易所代码（如 600000 -> 600000.SSE，无全局副作用 T1）。"""
    clean = str(code).strip()
    if "." in clean:
        return clean
    return f"{clean}.{exchange_of(clean)}"


def from_exchange_symbol(symbol: str) -> str:
    """统一交易所代码 → 6 位股票代码。"""
    return symbol.split(".", 1)[0]


def get_spec(symbol: str, registry: ContractRegistry | None = None) -> ContractSpec:
    """按注册表（或默认规则）获取合约规格。"""
    reg = registry if registry is not None else ContractRegistry()
    return reg.get(symbol)


def required_funds(symbol: str, price: float, volume: float, registry: ContractRegistry | None = None) -> float:
    """买入或开仓所需资金。"""
    spec = get_spec(symbol, registry=registry)
    return price * volume * spec.size * spec.margin_ratio

"""交易统一数据模型（迁移自 mini_trader/models.py，统一 tz-aware 时间戳 T2）。"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from alphapilot.core.clock import CN_TZ


def _now_shanghai() -> datetime:
    return datetime.now(CN_TZ)


class Direction(Enum):
    LONG = "多"
    SHORT = "空"


class Offset(Enum):
    """开平标志：期货需要；股票、现货用 NONE。"""

    NONE = ""
    OPEN = "开"
    CLOSE = "平"
    CLOSE_TODAY = "平今"
    CLOSE_YESTERDAY = "平昨"


class Status(Enum):
    SUBMITTING = "提交中"
    NOT_TRADED = "未成交"
    PART_TRADED = "部分成交"
    ALL_TRADED = "全部成交"
    CANCELLED = "已撤销"
    REJECTED = "拒单"


class Market(Enum):
    STOCK = "A股"
    FUTURES = "期货"
    CRYPTO = "加密现货"


TERMINAL_STATUSES: frozenset[Status] = frozenset({Status.ALL_TRADED, Status.CANCELLED, Status.REJECTED})

_EXCHANGE_TO_MARKET: dict[str, Market] = {
    "SSE": Market.STOCK,
    "SZSE": Market.STOCK,
    "BSE": Market.STOCK,
    "SHFE": Market.FUTURES,
    "INE": Market.FUTURES,
    "DCE": Market.FUTURES,
    "CZCE": Market.FUTURES,
    "CFFEX": Market.FUTURES,
    "GFEX": Market.FUTURES,
    "BINANCE": Market.CRYPTO,
    "OKX": Market.CRYPTO,
}


def split_symbol(symbol: str) -> tuple[str, str]:
    """将统一代码拆分为 (代码, 交易所)，如 600000.SSE -> ('600000', 'SSE')。"""
    if "." not in symbol:
        raise ValueError(f"内部代码必须是 <代码>.<交易所> 格式：{symbol}")
    code, exchange = symbol.rsplit(".", 1)
    return code, exchange


def market_of(symbol: str) -> Market:
    _, exchange = split_symbol(symbol)
    if exchange not in _EXCHANGE_TO_MARKET:
        raise ValueError(f"未知交易所：{exchange}")
    return _EXCHANGE_TO_MARKET[exchange]


def opposite(direction: Direction) -> Direction:
    return Direction.SHORT if direction is Direction.LONG else Direction.LONG


@dataclass
class TickData:
    symbol: str
    dt: datetime
    last_price: float
    bid_price_1: float = 0.0
    ask_price_1: float = 0.0
    bid_volume_1: float = 0.0
    ask_volume_1: float = 0.0
    limit_up: float = 0.0
    limit_down: float = 0.0


@dataclass
class BarData:
    symbol: str
    dt: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    interval: str = "1m"


@dataclass
class OrderRequest:
    symbol: str
    direction: Direction
    price: float
    volume: float
    offset: Offset = Offset.NONE
    client_order_id: str = ""
    strategy: str = ""


@dataclass
class OrderData:
    client_order_id: str
    symbol: str
    direction: Direction
    price: float
    volume: float
    offset: Offset = Offset.NONE
    traded: float = 0.0
    status: Status = Status.SUBMITTING
    exchange_order_id: str = ""
    reason: str = ""
    strategy: str = ""
    created_at: datetime = field(default_factory=_now_shanghai)
    updated_at: datetime = field(default_factory=_now_shanghai)

    @property
    def is_active(self) -> bool:
        return self.status not in TERMINAL_STATUSES

    @property
    def remaining(self) -> float:
        return max(self.volume - self.traded, 0.0)


@dataclass
class TradeData:
    trade_id: str
    client_order_id: str
    symbol: str
    direction: Direction
    price: float
    volume: float
    offset: Offset = Offset.NONE
    exchange_order_id: str = ""
    dt: datetime = field(default_factory=_now_shanghai)


@dataclass
class PositionData:
    symbol: str
    direction: Direction
    volume: float = 0.0
    yd_volume: float = 0.0
    frozen: float = 0.0
    price: float = 0.0
    realized_pnl: float = 0.0

    @property
    def td_volume(self) -> float:
        return self.volume - self.yd_volume


@dataclass
class AccountData:
    account_id: str
    balance: float
    frozen: float = 0.0
    margin: float = 0.0

    @property
    def available(self) -> float:
        return self.balance - self.frozen - self.margin


_ENUM_FIELDS: dict[str, type[Enum]] = {"direction": Direction, "offset": Offset, "status": Status}
_DATETIME_FIELDS: set[str] = {"dt", "created_at", "updated_at"}


def to_dict(obj: Any) -> dict[str, Any]:
    """dataclass → 可 JSON 序列化字典（Enum 存成员名，datetime 存 ISO 字符串）。"""
    out: dict[str, Any] = {}
    for f in dataclasses.fields(obj):
        value = getattr(obj, f.name)
        if isinstance(value, Enum):
            value = value.name
        elif isinstance(value, datetime):
            value = value.isoformat()
        out[f.name] = value
    return out


def from_dict[T](cls: type[T], data: dict[str, Any]) -> T:
    """to_dict 的逆操作。"""
    kwargs = dict(data)
    for name, enum_cls in _ENUM_FIELDS.items():
        if name in kwargs and isinstance(kwargs[name], str):
            kwargs[name] = enum_cls[kwargs[name]]
    for name in _DATETIME_FIELDS:
        if name in kwargs and isinstance(kwargs[name], str):
            kwargs[name] = datetime.fromisoformat(kwargs[name])
    return cls(**kwargs)

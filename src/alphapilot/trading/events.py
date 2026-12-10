"""交易事件常量与 Event 数据类（迁移自 mini_trader/events.py）。"""

import time
from dataclasses import dataclass, field
from typing import Any

EVENT_TICK = "tick"
EVENT_BAR = "bar"
EVENT_ORDER = "order"
EVENT_TRADE = "trade"
EVENT_CANCEL_REJECT = "cancel_reject"
EVENT_TIMER = "timer"
EVENT_ERROR = "error"
EVENT_SIGNAL = "signal"
EVENT_GATEWAY = "gateway"


@dataclass
class Event:
    type: str
    data: Any = None
    ts: float = field(default_factory=time.perf_counter)

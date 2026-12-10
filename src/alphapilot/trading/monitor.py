"""实时行情断流检测、心跳看门狗与告警去重管理器（迁移自 mini_trader/monitor.py，T9）。"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

LEVELS: dict[str, str] = {
    "P0": "致命：电话 + 即时消息，立即处理",
    "P1": "严重：即时消息，尽快处理",
    "P2": "警告：即时消息，当日处理",
    "P3": "信息：邮件 / 日报，知悉即可",
}


class StalenessMonitor:
    """行情断流检测器。"""

    def __init__(self, max_silence_sec: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_silence = max_silence_sec
        self.clock = clock
        self.last_seen: dict[str, float] = {}

    def watch(self, symbol: str) -> None:
        self.last_seen.setdefault(symbol, self.clock())

    def on_tick(self, symbol: str) -> None:
        self.last_seen[symbol] = self.clock()

    def check(self, in_session: bool = True) -> dict[str, float]:
        if not in_session:
            return {}
        now = self.clock()
        return {s: now - t for s, t in self.last_seen.items() if now - t > self.max_silence}


class HeartbeatWatchdog:
    """组件心跳看门狗。"""

    def __init__(self, timeout_sec: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.timeout = timeout_sec
        self.clock = clock
        self.last_beat: dict[str, float] = {}

    def beat(self, source: str) -> None:
        self.last_beat[source] = self.clock()

    def dead(self) -> list[str]:
        now = self.clock()
        return [s for s, t in self.last_beat.items() if now - t > self.timeout]


@dataclass
class Alert:
    level: str
    key: str
    title: str
    detail: str = ""
    ts: float = 0.0
    repeats: int = 0


@dataclass
class Silence:
    key_prefix: str
    until: float
    reason: str


@dataclass
class AlertManager:
    """告警分级、去重与静默抑制（P0 永不被静默）。"""

    dedupe_window_sec: float = 300.0
    clock: Callable[[], float] = time.time
    notifier: Callable[[Alert], None] | None = None
    sent: list[Alert] = field(default_factory=list)
    silences: list[Silence] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _last: dict[str, Alert] = field(default_factory=dict)

    def silence(self, key_prefix: str, duration_sec: float, reason: str) -> None:
        self.silences.append(Silence(key_prefix, self.clock() + duration_sec, reason))

    def fire(self, level: str, key: str, title: str, detail: str = "") -> str:
        if level not in LEVELS:
            raise ValueError(f"未知告警级别：{level}")
        now = self.clock()
        if level != "P0" and any(key.startswith(s.key_prefix) and now < s.until for s in self.silences):
            self.stats["silenced"] += 1
            return "silenced"
        last = self._last.get(key)
        if last is not None and now - last.ts < self.dedupe_window_sec:
            last.repeats += 1
            self.stats["deduped"] += 1
            return "deduped"
        alert = Alert(level, key, title, detail, now)
        self._last[key] = alert
        self.sent.append(alert)
        self.stats["sent"] += 1
        if self.notifier:
            self.notifier(alert)
        return "sent"

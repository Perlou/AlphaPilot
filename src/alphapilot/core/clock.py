"""时间来源（architecture.md §7.5）。

业务代码不直接调用 datetime.now()：时刻统一用带时区的 UTC，交易日按 Asia/Shanghai 的日历日定义。
测试注入 FrozenClock，保证同一个提交跑两次结果一致。
"""

import time
from datetime import UTC, date, datetime, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

CN_TZ: Final = ZoneInfo("Asia/Shanghai")


class Clock(Protocol):
    def now_utc(self) -> datetime: ...

    def today_cn(self) -> date: ...

    def monotonic(self) -> float: ...


class SystemClock:
    """真实时钟。"""

    def now_utc(self) -> datetime:
        return datetime.now(UTC)

    def today_cn(self) -> date:
        return datetime.now(CN_TZ).date()

    def monotonic(self) -> float:
        return time.monotonic()


class FrozenClock:
    """测试时钟：只有调用 advance 或 set 时才会走动，并且不能倒退。"""

    def __init__(self, at: datetime) -> None:
        self._check_aware(at)
        self._at = at.astimezone(UTC)  # 内部统一存 UTC：有夏令时的时区按墙上时间做加减，会让时刻和 monotonic 对不上
        self._mono = 0.0

    @staticmethod
    def _check_aware(at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FrozenClock 只接受带时区的 datetime")

    def now_utc(self) -> datetime:
        return self._at

    def today_cn(self) -> date:
        return self._at.astimezone(CN_TZ).date()

    def monotonic(self) -> float:
        return self._mono

    def advance(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError("时钟不能倒退")
        self._at += delta
        self._mono += delta.total_seconds()

    def set(self, at: datetime) -> None:
        self._check_aware(at)
        if at < self._at:
            raise ValueError("时钟不能倒退")
        self._mono += (at - self._at).total_seconds()
        self._at = at.astimezone(UTC)

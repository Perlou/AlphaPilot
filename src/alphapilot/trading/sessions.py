"""交易日历与交易时段（迁移自 mini_trader/sessions.py）。"""

from __future__ import annotations

import bisect
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta

A_SHARE_SESSIONS: list[tuple[time, time]] = [(time(9, 15), time(11, 30)), (time(13, 0), time(15, 0))]
FUTURES_DAY_SESSIONS: list[tuple[time, time]] = [
    (time(9, 0), time(10, 15)),
    (time(10, 30), time(11, 30)),
    (time(13, 30), time(15, 0)),
]
FUTURES_NIGHT_SESSION: tuple[time, time] = (time(21, 0), time(23, 0))


class TradingCalendar:
    """基于有序交易日集合的日历查询。"""

    def __init__(self, days: Iterable[date]) -> None:
        self.days = sorted(set(days))
        self._set = set(self.days)

    def is_trading_day(self, d: date) -> bool:
        return d in self._set

    def next_trading_day(self, d: date) -> date | None:
        i = bisect.bisect_right(self.days, d)
        return self.days[i] if i < len(self.days) else None

    def prev_trading_day(self, d: date) -> date | None:
        i = bisect.bisect_left(self.days, d)
        return self.days[i - 1] if i > 0 else None

    def trading_day_of(
        self,
        dt: datetime,
        night_start: time = time(20, 0),
        night_end: time = time(3, 0),
    ) -> date | None:
        t, d = dt.time(), dt.date()
        if t >= night_start:
            return self.next_trading_day(d)
        if t < night_end:
            return self.next_trading_day(d - timedelta(days=1))
        return d if self.is_trading_day(d) else None


def in_sessions(t: time, sessions: list[tuple[time, time]]) -> bool:
    return any(start <= t <= end for start, end in sessions)


def in_a_share_session(dt: datetime, calendar: TradingCalendar) -> bool:
    return calendar.is_trading_day(dt.date()) and in_sessions(dt.time(), A_SHARE_SESSIONS)

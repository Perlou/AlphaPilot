"""交易日定时调度器（Scheduler）：交易日 16:30 依次触发 data.update → pipeline.daily → monitor.daily（ROADMAP M6）。

使用纯 asyncio + Asia/Shanghai 时区实现，无外部重调度框架依赖，且每次投递均携带幂等 unique_key，
多实例或重启不会重复触发同一交易日流水线。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alphapilot.db.jobs import enqueue_job_async
from alphapilot.llm.prices import HolidayCalendar

_LOG = structlog.get_logger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def is_cn_trading_day(d: date, *, calendar: HolidayCalendar | None = None) -> bool:
    """判断给定日期是否为 A 股交易日（排除周末与已登记法定节假日）。"""
    if d.weekday() >= 5:
        return False
    if calendar is not None:
        return calendar.is_cn_holiday(d) is not True
    return True


class TradingScheduler:
    """交易日 16:30 定时调度器（按需串联触发 data.update → pipeline.daily → monitor.daily）。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        trigger_time: time = time(16, 30),
        universe_id: str = "hs300_current",
        account_id: str = "paper-main",
        check_interval_s: float = 30.0,
        now_fn: Callable[[], datetime] | None = None,
        calendar: HolidayCalendar | None = None,
    ) -> None:
        self._sf = session_factory
        self._trigger_time = trigger_time
        self._universe_id = universe_id
        self._account_id = account_id
        self._check_interval_s = check_interval_s
        self._now_fn = now_fn or (lambda: datetime.now(SHANGHAI_TZ))
        self._calendar = calendar
        self._last_dispatched_day: date | None = None

    async def tick_once(self) -> int | None:
        """执行单次时钟检查；若当前为交易日且已到 16:30 则幂等投递串联任务。"""
        now_cn = self._now_fn().astimezone(SHANGHAI_TZ)
        today = now_cn.date()
        if not is_cn_trading_day(today, calendar=self._calendar):
            return None
        if now_cn.time() < self._trigger_time:
            return None
        if self._last_dispatched_day == today:
            return None

        td_str = today.isoformat()
        async with self._sf() as session:
            job_id = await enqueue_job_async(
                session,
                kind="data.update",
                payload={
                    "date": td_str,
                    "universe_id": self._universe_id,
                    "account_id": self._account_id,
                    "chain": True,
                    "source": "scheduler",
                },
                unique_key=f"data.update:{td_str}:sched",
            )
            await session.commit()

        self._last_dispatched_day = today
        _LOG.info("scheduler.dispatched_daily_chain", trade_date=td_str, job_id=job_id)
        return job_id

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        """后台巡检循环，直到收到 stop_event。"""
        while not stop_event.is_set():
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.warning("scheduler.tick_error", error=str(exc))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._check_interval_s)

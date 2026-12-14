"""另类数据 Point-in-Time 时间对齐（15:00 Asia/Shanghai 收盘截断铁律）。"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from datetime import date, datetime, time
from typing import Literal
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
MARKET_CLOSE_CUTOFF = time(15, 0, 0)
TimestampPrecision = Literal["exact", "date_only"]


def cutoff_datetime_for_trade_date(trade_date: date) -> datetime:
    """返回交易日当天 15:00:00（Asia/Shanghai）的收盘截断时刻。"""
    return datetime(trade_date.year, trade_date.month, trade_date.day, 15, 0, 0, tzinfo=SHANGHAI_TZ)


def normalize_published_at(
    published_at: datetime | date,
    *,
    precision: TimestampPrecision = "exact",
) -> datetime:
    """将发布时间规范化至 Asia/Shanghai 带时区 datetime。

    规则：
    - 无时区（naive）datetime 一律拒绝，防止隐式时区偏移造成前视泄漏；
    - 仅含日期（`date` 或 `precision="date_only"`）保守归一为当日 15:00:01+08:00，
      强制顺延至下一个交易日，绝不产生盘中前视。
    """
    if isinstance(published_at, datetime):
        if published_at.tzinfo is None or published_at.utcoffset() is None:
            raise ValueError("published_at 必须包含明确的时区信息（拒绝 naive datetime）")
        dt_cn = published_at.astimezone(SHANGHAI_TZ)
        if precision == "date_only":
            return datetime(dt_cn.year, dt_cn.month, dt_cn.day, 15, 0, 1, tzinfo=SHANGHAI_TZ)
        return dt_cn
    return datetime(published_at.year, published_at.month, published_at.day, 15, 0, 1, tzinfo=SHANGHAI_TZ)


def map_effective_trade_date(
    published_at: datetime | date,
    calendar: Sequence[date],
    *,
    precision: TimestampPrecision = "exact",
    calendar_sorted: bool = False,
) -> date | None:
    """按 15:00 截断规则把文档发布时间映射到有效交易日。

    - 若发布日 d 在交易日历内且时刻 <= 15:00:00 (Asia/Shanghai)：映射为 d；
    - 若发布日不在交易日历内，或时刻严格晚于 15:00:00：映射为 d 之后的下一个交易日；
    - 若日历末尾之后没有更晚交易日：返回 None。
    """
    if not calendar:
        return None
    cal: Sequence[date] = calendar if calendar_sorted else tuple(sorted(set(calendar)))
    dt_cn = normalize_published_at(published_at, precision=precision)
    d = dt_cn.date()
    t = dt_cn.time()

    idx = bisect_left(cal, d)
    if idx < len(cal) and cal[idx] == d and t <= MARKET_CLOSE_CUTOFF:
        return d

    next_idx = bisect_right(cal, d)
    if next_idx < len(cal):
        return cal[next_idx]
    return None

"""另类事件流 Point-in-Time 日频宽表聚合（dates × codes）与截断等价验证。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

import numpy as np
import pandas as pd

from alphapilot.quant.alt.pit import (
    TimestampPrecision,
    cutoff_datetime_for_trade_date,
    map_effective_trade_date,
    normalize_published_at,
)

ALT_DSL_FIELDS: tuple[str, ...] = ("news_sent", "news_cnt", "ann_sent", "ann_cnt", "alt_sent")
ALT_DSL_FIELD_SET: frozenset[str] = frozenset(ALT_DSL_FIELDS)


@dataclass(frozen=True)
class ScoredEvent:
    """已打分的单条个股新闻/公告事件（用于聚合为日频宽表）。"""

    symbol: str
    doc_type: Literal["news", "announcement", "report"]
    published_at: datetime
    score: float
    confidence: float = 1.0
    timestamp_precision: TimestampPrecision = "exact"


def align_events_to_panel(
    events: Sequence[ScoredEvent],
    dates: pd.DatetimeIndex,
    codes: pd.Index,
    *,
    ann_weight: float = 1.5,
) -> dict[str, pd.DataFrame]:
    """将带时间戳的情绪事件按 15:00 PIT 规则聚合为 5 张日频宽表。

    返回键：
    - `news_sent`：当日有效新闻加权情绪均值（无新闻日为 NaN）
    - `news_cnt`：当日有效新闻篇数（无新闻日为 0.0）
    - `ann_sent`：当日有效公告加权情绪均值（无公告日为 NaN）
    - `ann_cnt`：当日有效公告篇数（无公告日为 0.0）
    - `alt_sent`：合并新闻 + 公告（公告 1.5x 权重）的当日加权情绪均值（无事件日为 NaN）
    """
    n_dates = len(dates)
    n_codes = len(codes)
    cal: list[date] = [pd.Timestamp(d).date() for d in dates]
    cal_sorted: tuple[date, ...] = tuple(sorted(set(cal)))
    date_pos: dict[date, int] = {d: i for i, d in enumerate(cal)}
    code_pos: dict[str, int] = {str(c): j for j, c in enumerate(codes)}

    news_num = np.zeros((n_dates, n_codes), dtype=float)
    news_den = np.zeros((n_dates, n_codes), dtype=float)
    news_cnt = np.zeros((n_dates, n_codes), dtype=float)

    ann_num = np.zeros((n_dates, n_codes), dtype=float)
    ann_den = np.zeros((n_dates, n_codes), dtype=float)
    ann_cnt = np.zeros((n_dates, n_codes), dtype=float)

    alt_num = np.zeros((n_dates, n_codes), dtype=float)
    alt_den = np.zeros((n_dates, n_codes), dtype=float)

    for ev in events:
        if ev.doc_type not in ("news", "announcement"):
            continue
        j = code_pos.get(str(ev.symbol))
        if j is None:
            continue
        eff_d = map_effective_trade_date(
            ev.published_at,
            cal_sorted,
            precision=ev.timestamp_precision,
            calendar_sorted=True,
        )
        if eff_d is None:
            continue
        i = date_pos.get(eff_d)
        if i is None:
            continue
        if not np.isfinite(ev.score):
            continue
        w = max(float(ev.confidence), 0.1)
        if ev.doc_type == "news":
            news_num[i, j] += ev.score * w
            news_den[i, j] += w
            news_cnt[i, j] += 1.0
            alt_num[i, j] += ev.score * w
            alt_den[i, j] += w
        else:
            ann_num[i, j] += ev.score * w
            ann_den[i, j] += w
            ann_cnt[i, j] += 1.0
            w_ann = w * ann_weight
            alt_num[i, j] += ev.score * w_ann
            alt_den[i, j] += w_ann

    with np.errstate(divide="ignore", invalid="ignore"):
        news_sent = np.where(news_den > 0.0, news_num / news_den, np.nan)
        ann_sent = np.where(ann_den > 0.0, ann_num / ann_den, np.nan)
        alt_sent = np.where(alt_den > 0.0, alt_num / alt_den, np.nan)

    return {
        "news_sent": pd.DataFrame(news_sent, index=dates, columns=codes),
        "news_cnt": pd.DataFrame(news_cnt, index=dates, columns=codes),
        "ann_sent": pd.DataFrame(ann_sent, index=dates, columns=codes),
        "ann_cnt": pd.DataFrame(ann_cnt, index=dates, columns=codes),
        "alt_sent": pd.DataFrame(alt_sent, index=dates, columns=codes),
    }


def check_alt_truncation_equivalence(
    events: Sequence[ScoredEvent],
    dates: pd.DatetimeIndex,
    codes: pd.Index,
    *,
    cut: date,
) -> bool:
    """验证截断等价不变式：仅保留 <= cut 15:00 事件生成的宽表与全量宽表在 <= cut 区间逐元素相等。"""
    cutoff_dt = cutoff_datetime_for_trade_date(cut)
    cut_ts = pd.Timestamp(cut)

    full_panels = align_events_to_panel(events, dates, codes)
    filtered_events = [
        ev for ev in events if normalize_published_at(ev.published_at, precision=ev.timestamp_precision) <= cutoff_dt
    ]
    sub_dates = dates[dates <= cut_ts]
    trunc_panels = align_events_to_panel(filtered_events, sub_dates, codes)

    for fld in ALT_DSL_FIELDS:
        a = full_panels[fld].loc[sub_dates].to_numpy(dtype=float)
        b = trunc_panels[fld].to_numpy(dtype=float)
        if not np.array_equal(a, b, equal_nan=True):
            return False
    return True

"""样本切分与防泄漏窗口模型（quant-core.md §12.1，spec v1.3.2）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Any

import pandas as pd


class Window(StrEnum):
    """样本时间窗口枚举（trials 表只落盘 IS / HOLDOUT / RESERVED）。"""

    IS = "IS"
    EMBARGO = "EMBARGO"
    HOLDOUT = "HOLDOUT"
    RESERVED = "RESERVED"
    FORWARD = "FORWARD"


def _to_date(val: date | datetime | pd.Timestamp | str) -> date:
    if isinstance(val, pd.Timestamp):
        return val.date()
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val)[:10])


def signal_dates(
    calendar: pd.DatetimeIndex,
    start: date | pd.Timestamp | str,
    end: date | pd.Timestamp | str,
    *,
    every: int = 5,
) -> pd.DatetimeIndex:
    """在 [start, end] 区间内每隔 every 个交易日抽取一个信号日。"""
    s_ts, e_ts = pd.Timestamp(_to_date(start)), pd.Timestamp(_to_date(end))
    sel = calendar[(calendar >= s_ts) & (calendar <= e_ts)]
    return sel[::every]


def label_safe(
    dates: pd.DatetimeIndex,
    calendar: pd.DatetimeIndex,
    *,
    horizon: int,
    end: date | pd.Timestamp | str,
) -> pd.DatetimeIndex:
    """仅保留标签在 end 及之前完整实现的信号日：pos(t) + 1 + horizon <= pos(last <= end)。"""
    if len(dates) == 0:
        return dates
    end_ts = pd.Timestamp(_to_date(end))
    eligible = calendar[calendar <= end_ts]
    if len(eligible) == 0:
        return pd.DatetimeIndex([])
    last_pos = int(calendar.get_indexer(pd.DatetimeIndex([eligible[-1]]))[0])
    pos = calendar.get_indexer(dates)
    ok = (pos >= 0) & (pos + 1 + horizon <= last_pos)
    return dates[ok]


@dataclass(frozen=True)
class SampleSplit:
    """不可变样本切分版本（IS / EMBARGO / HOLDOUT / RESERVED / FORWARD）。"""

    is_start: date
    is_end: date
    embargo_days: int
    holdout_start: date
    holdout_end: date
    data_end: date
    forward_start: date | None = None
    split_id: str = "custom"

    def __post_init__(self) -> None:
        if not (self.is_start < self.is_end < self.holdout_start <= self.holdout_end <= self.data_end):
            raise ValueError(
                "SampleSplit 日期顺序非法：必须满足 is_start < is_end < holdout_start <= holdout_end <= data_end"
            )
        if self.embargo_days < 0:
            raise ValueError("embargo_days 不能为负")

    @property
    def holdout_window_id(self) -> str:
        return f"ho:{self.holdout_start.isoformat()}:{self.holdout_end.isoformat()}"

    def data_cutoff_for_is(self) -> date:
        """G1 护栏：IS 工具可见数据的硬截断点。"""
        return self.is_end

    def window_of(self, d: date | datetime | pd.Timestamp | str) -> Window:
        """判断给定日期所属窗口。"""
        dt = _to_date(d)
        if dt <= self.is_end:
            return Window.IS
        if dt < self.holdout_start:
            return Window.EMBARGO
        if dt <= self.holdout_end:
            return Window.HOLDOUT
        if dt <= self.data_end:
            return Window.RESERVED
        if self.forward_start is not None and dt < self.forward_start:
            return Window.RESERVED
        return Window.FORWARD

    def touches_holdout(self, start: date | str, end: date | str) -> bool:
        """判断闭区间 [start, end] 是否与 HOLDOUT 窗口有交集。"""
        s, e = _to_date(start), _to_date(end)
        return s <= self.holdout_end and e >= self.holdout_start

    def touches_sealed(self, start: date | str, end: date | str) -> bool:
        """判断闭区间 [start, end] 是否触及任何封存窗口（EMBARGO / HOLDOUT / RESERVED）。"""
        s, e = _to_date(start), _to_date(end)
        sealed_end = max(self.data_end, self.forward_start) if self.forward_start is not None else self.data_end
        return s <= sealed_end and e > self.is_end

    def classify_range(self, start: date | str, end: date | str) -> Window:
        """按最敏感窗口规则（RESERVED > HOLDOUT > EMBARGO > IS / FORWARD）归类请求区间（spec v1.3）。"""
        s, e = _to_date(start), _to_date(end)
        if s > e:
            raise ValueError(f"区间起止非法：{s} > {e}")
        # 纯 FORWARD
        fwd_floor = self.forward_start if self.forward_start is not None else self.data_end
        if s > fwd_floor:
            return Window.FORWARD
        # 是否触及 RESERVED: (holdout_end, data_end] 或审批前过渡段
        if e > self.holdout_end and s <= fwd_floor:
            return Window.RESERVED
        if self.touches_holdout(s, e):
            return Window.HOLDOUT
        if e > self.is_end:
            return Window.EMBARGO
        return Window.IS

    def is_signal_dates(
        self,
        calendar: pd.DatetimeIndex,
        *,
        horizon: int = 5,
        sample_every: int = 5,
    ) -> pd.DatetimeIndex:
        """返回 IS 区间内标签安全（不跨 is_end）的信号日序列。"""
        raw = signal_dates(calendar, self.is_start, self.is_end, every=sample_every)
        return label_safe(raw, calendar, horizon=horizon, end=self.is_end)

    def holdout_signal_dates(
        self,
        calendar: pd.DatetimeIndex,
        *,
        horizon: int = 5,
        sample_every: int = 5,
    ) -> pd.DatetimeIndex:
        """返回 HOLDOUT 区间内满足 embargo 且标签安全的信号日序列（embargo=0 时与 qtc09 完全一致）。"""
        if self.embargo_days == 0:
            combined = signal_dates(calendar, self.is_start, self.holdout_end, every=sample_every)
            raw = combined[combined >= pd.Timestamp(self.holdout_start)]
        else:
            is_end_pos = int(calendar.searchsorted(pd.Timestamp(self.is_end), side="right")) - 1
            min_pos = min(len(calendar) - 1, max(0, is_end_pos + self.embargo_days + 1))
            eff_start = max(self.holdout_start, calendar[min_pos].date())
            raw = signal_dates(calendar, eff_start, self.holdout_end, every=sample_every)
        return label_safe(raw, calendar, horizon=horizon, end=self.data_end)

    def to_dict(self) -> dict[str, Any]:
        return {
            "split_id": self.split_id,
            "is_start": self.is_start.isoformat(),
            "is_end": self.is_end.isoformat(),
            "embargo_days": self.embargo_days,
            "holdout_start": self.holdout_start.isoformat(),
            "holdout_end": self.holdout_end.isoformat(),
            "data_end": self.data_end.isoformat(),
            "forward_start": self.forward_start.isoformat() if self.forward_start is not None else None,
            "holdout_window_id": self.holdout_window_id,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> SampleSplit:
        return cls(
            split_id=str(d.get("split_id", "custom")),
            is_start=_to_date(d["is_start"]),
            is_end=_to_date(d["is_end"]),
            embargo_days=int(d.get("embargo_days", 0)),
            holdout_start=_to_date(d["holdout_start"]),
            holdout_end=_to_date(d["holdout_end"]),
            data_end=_to_date(d["data_end"]),
            forward_start=_to_date(d["forward_start"]) if d.get("forward_start") else None,
        )


def qtc09_split(data_end: date | str = date(2025, 2, 28)) -> SampleSplit:
    """qtc Phase 10 09 课默认切分版本（M1–M5 及 golden 默认使用）。"""
    return SampleSplit(
        split_id="qtc09",
        is_start=date(2019, 7, 1),
        is_end=date(2022, 12, 31),
        embargo_days=0,
        holdout_start=date(2023, 1, 1),
        holdout_end=date(2025, 2, 14),
        data_end=_to_date(data_end),
    )


def make_split(
    spec: str | Mapping[str, Any],
    *,
    calendar: pd.DatetimeIndex,
    data_end: date | str | None = None,
    horizon: int = 5,
) -> SampleSplit:
    """从预设名或配置字典构造 SampleSplit，支持 `auto` 自动计算 holdout_end / data_end。"""
    resolved_data_end = _to_date(data_end) if data_end is not None else calendar[-1].date()
    if isinstance(spec, str):
        if spec == "qtc09":
            return qtc09_split(data_end=resolved_data_end)
        raise ValueError(f"未知的切分预设：{spec!r}")

    d_end_raw = spec.get("data_end", "auto")
    d_end = resolved_data_end if d_end_raw in ("auto", None) else _to_date(d_end_raw)

    ho_end_raw = spec.get("holdout_end", "auto")
    if ho_end_raw in ("auto", None):
        cal_up_to = calendar[calendar <= pd.Timestamp(d_end)]
        idx = max(0, len(cal_up_to) - 1 - (horizon + 5))
        ho_end = cal_up_to[idx].date()
    else:
        ho_end = _to_date(ho_end_raw)

    return SampleSplit(
        split_id=str(spec.get("split_id", "custom")),
        is_start=_to_date(spec["is_start"]),
        is_end=_to_date(spec["is_end"]),
        embargo_days=int(spec.get("embargo_days", 0)),
        holdout_start=_to_date(spec["holdout_start"]),
        holdout_end=ho_end,
        data_end=d_end,
        forward_start=_to_date(spec["forward_start"]) if spec.get("forward_start") else None,
    )

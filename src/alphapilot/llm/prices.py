"""LLM 按时段计价与 token 估算（llm-router.md §9.1 & §9.3）。"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time
from typing import Protocol
from zoneinfo import ZoneInfo

from alphapilot.llm.config import ModelCfg, PricingSchemeCfg
from alphapilot.llm.types import Message, Usage

PRICE_VERSION = "2026-11-08.v1"
CN_TZ = ZoneInfo("Asia/Shanghai")

_WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


class HolidayCalendar(Protocol):
    """节假日查询端口（由组合根注入交易日历，llm 层不直接 import data/，符合 R5）。"""

    def is_cn_holiday(self, day: date) -> bool | None: ...


def _parse_hhmm(raw: str) -> time:
    hh, mm = raw.split(":", 1)
    return time(int(hh), int(mm))


def _check_holiday(
    day_cn: date,
    scheme: PricingSchemeCfg,
    calendar: HolidayCalendar | None,
) -> bool | None:
    if day_cn.isoformat() in scheme.holiday_overrides:
        return True
    if calendar is not None:
        return calendar.is_cn_holiday(day_cn)
    return None


def is_peak(
    ts: datetime,
    scheme: PricingSchemeCfg,
    *,
    calendar: HolidayCalendar | None = None,
) -> bool:
    """判断给定时点是否落在 DeepSeek 高峰时段（UTC 周一至周五，不含中国法定节假日）。"""
    u = ts.astimezone(UTC)
    if u.weekday() >= 5:
        return False

    d_cn = u.astimezone(CN_TZ).date()
    hol = _check_holiday(d_cn, scheme, calendar)
    if hol is True or (hol is None and scheme.unknown_holiday_policy == "off_peak"):
        return False

    u_time = u.time()
    for w in scheme.peak_windows:
        days = {_WEEKDAY_MAP[d] for d in w.days}
        if u.weekday() in days and _parse_hhmm(w.start) <= u_time < _parse_hhmm(w.end):
            return True
    return False


def cost_usd(
    model_cfg: ModelCfg,
    usage: Usage,
    t_start: datetime,
    t_end: datetime,
    *,
    schemes: dict[str, PricingSchemeCfg] | None = None,
    calendar: HolidayCalendar | None = None,
) -> tuple[float, bool | None]:
    """按模型计价方案计算美元成本，返回 (cost_usd, peak_flag)。"""
    p = model_cfg.pricing
    if p.scheme == "flat":
        out_price = p.output[0] if isinstance(p.output, list) else float(p.output)
        total = (
            usage.input_cache_miss * p.input
            + usage.input_cache_hit * p.cache_read
            + usage.cache_write * p.cache_write_5m
            + usage.output * out_price
        ) / 1e6
        return round(total, 8), None

    scheme = (schemes or {}).get(p.scheme, PricingSchemeCfg())
    peak = is_peak(t_start, scheme, calendar=calendar) or (
        scheme.straddle_policy == "peak_if_any" and is_peak(t_end, scheme, calendar=calendar)
    )
    idx = 0 if peak else 1
    hit_price = p.cache_hit[idx] if len(p.cache_hit) > idx else 0.0
    miss_price = p.cache_miss[idx] if len(p.cache_miss) > idx else 0.0
    out_price = (p.output[idx] if len(p.output) > idx else 0.0) if isinstance(p.output, list) else float(p.output)
    total = (usage.input_cache_hit * hit_price + usage.input_cache_miss * miss_price + usage.output * out_price) / 1e6
    return round(total, 8), peak


def estimate_input_tokens(messages: list[Message]) -> int:
    """保守估算输入 token：ceil(中日韩字符数 * 0.7 + 其余字符数 * 0.3)。"""
    cjk = 0
    other = 0
    for m in messages:
        text = m.content or ""
        for ch in text:
            code = ord(ch)
            if (0x4E00 <= code <= 0x9FFF) or (0x3400 <= code <= 0x4DBF) or (0x3000 <= code <= 0x303F):
                cjk += 1
            else:
                other += 1
        if m.tool_calls:
            for tc in m.tool_calls:
                other += len(tc.name) + len(str(tc.arguments))
        if m.reasoning and m.reasoning.text:
            other += len(m.reasoning.text)
    return max(1, math.ceil(cjk * 0.7 + other * 0.3))


def estimate_cost_usd(
    model_cfg: ModelCfg,
    messages: list[Message],
    est_output_tokens: int,
    now: datetime,
    *,
    schemes: dict[str, PricingSchemeCfg] | None = None,
    calendar: HolidayCalendar | None = None,
) -> float:
    """调用前按 cache_miss 与 est_output_tokens 保守预估美元费用。"""
    est_in = estimate_input_tokens(messages)
    usage = Usage(input_cache_miss=est_in, output=est_output_tokens)
    est, _ = cost_usd(model_cfg, usage, now, now, schemes=schemes, calendar=calendar)
    return est

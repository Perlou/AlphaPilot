"""研究时间口径：月末/周频调仓日、成交估值价、持有期收益与前瞻收益（R13，迁移自 factor_tools.py）。"""

from datetime import date
from typing import Literal

import numpy as np
import pandas as pd

from alphapilot.quant.contracts import FactorPanelLike


def month_ends(calendar: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """返回交易日历中每月最后一个交易日。"""
    s = pd.Series(calendar, index=calendar)
    return pd.DatetimeIndex(s.groupby(calendar.to_period("M")).last().to_numpy())


def rebalance_dates(
    calendar: pd.DatetimeIndex,
    start: date | pd.Timestamp | str,
    end: date | pd.Timestamp | str,
    *,
    freq: Literal["M", "W"] = "M",
) -> pd.DatetimeIndex:
    """按月度（月末最后交易日）或周度（每周最后交易日）生成调仓日。"""
    s_ts, e_ts = pd.Timestamp(start), pd.Timestamp(end)
    if freq == "M":
        pts = month_ends(calendar)
    elif freq == "W":
        s = pd.Series(calendar, index=calendar)
        pts = pd.DatetimeIndex(s.groupby(calendar.to_period("W")).last().to_numpy())
    else:
        raise ValueError(f"不支持的调仓频率：{freq!r}（可选 'M' 或 'W'）")
    return pts[(pts >= s_ts) & (pts <= e_ts)]


def exec_price(panel: FactorPanelLike) -> pd.DataFrame:
    """成交与估值价格（后复权）：能交易时用复权开盘价，停牌时沿用最近复权收盘价。"""
    return panel.adj_open.fillna(panel.adj_close.ffill())


def _loc_int(cal: pd.DatetimeIndex, dt: pd.Timestamp) -> int:
    loc = cal.get_loc(dt)
    if not isinstance(loc, (int, np.integer)):
        raise KeyError(f"日期在日历中不唯一：{dt}")
    return int(loc)


def _next_rebalance(calendar: pd.DatetimeIndex, dates: pd.DatetimeIndex) -> pd.DatetimeIndex:
    me = month_ends(calendar)
    nxt: list[object] = list(dates[1:])
    later = me[me > dates[-1]]
    nxt.append(later[0] if len(later) else pd.NaT)
    return pd.DatetimeIndex(nxt)


def period_returns(panel: FactorPanelLike, dates: pd.DatetimeIndex) -> pd.DataFrame:
    """持有期收益（R13）：t 日收盘出信号 → t+1 日开盘买入 → 下一调仓日 t' 的次日开盘卖出。"""
    cal = panel.dates
    px = exec_price(panel)
    entry = cal.get_indexer(dates) + 1
    nxt = _next_rebalance(cal, dates)
    exit_list: list[int] = []
    for d in nxt:
        if pd.notna(d):
            pos = _loc_int(cal, pd.Timestamp(d)) + 1
            exit_list.append(pos if pos < len(cal) else -1)
        else:
            exit_list.append(-1)
    exit_idx = np.array(exit_list, dtype=int)
    out = pd.DataFrame(np.nan, index=dates, columns=panel.codes, dtype=float)
    ok = (entry < len(cal)) & (exit_idx > 0)
    out.loc[dates[ok]] = px.iloc[exit_idx[ok]].to_numpy(dtype=float) / px.iloc[entry[ok]].to_numpy(dtype=float) - 1.0
    return out


def forward_returns(panel: FactorPanelLike, dates: pd.DatetimeIndex, h: int) -> pd.DataFrame:
    """前瞻收益：t+1 日开盘买入、持有 h 个交易日后开盘卖出（用于周频研究与 IC 衰减）。"""
    cal = panel.dates
    px = exec_price(panel)
    a = cal.get_indexer(dates) + 1
    b = a + h
    out = pd.DataFrame(np.nan, index=dates, columns=panel.codes, dtype=float)
    ok = (a >= 0) & (b < len(cal))
    out.loc[dates[ok]] = px.iloc[b[ok]].to_numpy(dtype=float) / px.iloc[a[ok]].to_numpy(dtype=float) - 1.0
    return out


def bench_period_returns(
    panel: FactorPanelLike,
    dates: pd.DatetimeIndex,
    name: str = "hs300",
) -> pd.Series:
    """基准指数在相同持有期（t+1 开盘 → t'+1 开盘）的收益。"""
    cal = panel.dates
    o = panel.bench[f"{name}_open"]
    entry = cal.get_indexer(dates) + 1
    nxt = _next_rebalance(cal, dates)
    vals: list[float] = []
    for i, d in zip(entry, nxt, strict=True):
        if pd.isna(d) or i >= len(cal):
            vals.append(float("nan"))
            continue
        pos = _loc_int(cal, pd.Timestamp(d)) + 1
        if pos >= len(cal):
            vals.append(float("nan"))
        else:
            vals.append(float(o.iloc[pos] / o.iloc[i] - 1.0))
    return pd.Series(vals, index=dates, name=name, dtype=float)

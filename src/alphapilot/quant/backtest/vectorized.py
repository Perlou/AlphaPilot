"""单资产向量化回测（迁移自 phase-4 bt_core.vectorized_backtest）。"""

from typing import Literal

import pandas as pd


def vectorized_backtest(
    close: pd.Series,
    signal: pd.Series,
    cost_rate: float = 0.0,
    open_: pd.Series | None = None,
    execution: Literal["close", "next_open"] = "close",
) -> pd.DataFrame:
    """单资产向量化回测（价格应为等比后复权价）。"""
    sig = signal.reindex(close.index).fillna(0.0).astype(float)
    if execution == "close":
        ret = close.pct_change(fill_method=None).fillna(0.0)
        pos = sig.shift(1).fillna(0.0)
        turnover = pos.diff().abs()
        turnover.iloc[0] = abs(float(pos.iloc[0]))
        gross = pos * ret
        cost = turnover * cost_rate
        net = gross - cost
    elif execution == "next_open":
        if open_ is None:
            raise ValueError("execution='next_open' 需要提供 open_（后复权开盘价）")
        w_new = sig.shift(1).fillna(0.0)
        w_old = sig.shift(2).fillna(0.0)
        r_on = (open_ / close.shift(1) - 1.0).fillna(0.0)
        r_id = (close / open_ - 1.0).fillna(0.0)
        w_drift = w_old * (1.0 + r_on) / (1.0 + w_old * r_on)
        turnover = (w_new - w_drift).abs()
        gross = (1.0 + w_old * r_on) * (1.0 + w_new * r_id) - 1.0
        net = (1.0 + w_old * r_on) * (1.0 - cost_rate * turnover) * (1.0 + w_new * r_id) - 1.0
        cost = gross - net
        pos = w_new
    else:
        raise ValueError(f"未知的 execution：{execution!r}")

    return pd.DataFrame(
        {
            "pos": pos,
            "gross": gross,
            "cost": cost,
            "ret": net,
            "nav": (1.0 + net).cumprod(),
            "turnover": turnover,
        }
    )

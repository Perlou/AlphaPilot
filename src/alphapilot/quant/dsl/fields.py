"""因子 DSL 日频字段提取（R3：全部价格字段统一为等比后复权口径；零依赖 data 包）。"""

import pandas as pd

from alphapilot.quant.contracts import FactorPanelLike


def daily_fields(panel: FactorPanelLike) -> dict[str, pd.DataFrame]:
    """返回 DSL 可用的 9 个日频宽表字段（价格全部后复权，保证跨除权日可比）。"""
    adj = panel.adj_factor
    vwap = (panel.amount / panel.volume.where(panel.volume > 0)) * adj
    return {
        "open": panel.adj_open,
        "high": panel.high * adj,
        "low": panel.low * adj,
        "close": panel.adj_close,
        "volume": panel.volume,
        "amount": panel.amount,
        "turnover": panel.turnover,
        "vwap": vwap,
        "ret": panel.daily_ret,
    }

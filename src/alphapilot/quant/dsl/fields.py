"""因子 DSL 日频字段提取（R3：全部价格字段统一为等比后复权口径；零依赖 data 包）。"""

from collections.abc import Mapping

import pandas as pd

from alphapilot.quant.alt.panel_align import ALT_DSL_FIELD_SET
from alphapilot.quant.contracts import FactorPanelLike


def daily_fields(panel: FactorPanelLike) -> dict[str, pd.DataFrame]:
    """返回 DSL 可用的日频宽表字段（9 个量价后复权字段 + 可选另类情绪宽表字段）。"""
    adj = panel.adj_factor
    vwap = (panel.amount / panel.volume.where(panel.volume > 0)) * adj
    out: dict[str, pd.DataFrame] = {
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
    raw_alt: Mapping[str, pd.DataFrame] | None = getattr(panel, "alt_fields", None)
    if raw_alt:
        out.update({k: df for k, df in raw_alt.items() if k in ALT_DSL_FIELD_SET and isinstance(df, pd.DataFrame)})
    return out

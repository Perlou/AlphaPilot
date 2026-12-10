"""内置因子计算（迁移自 factor_tools.build_factors 与 mini_quant/factors/builtin.py）。"""

from typing import Literal

import numpy as np
import pandas as pd

from alphapilot.quant.contracts import FactorPanelLike
from alphapilot.quant.factors.pit import pit_merge

FACTOR_LABELS: dict[str, str] = {
    "ep": "EP 盈利收益率",
    "bp": "BP 账面市值比",
    "roe": "ROE (TTM)",
    "mom_12_1": "动量 12-1",
    "rev_1m": "短期反转 1M",
    "lowvol": "低波动 60D",
    "lowturn": "低换手 20D",
    "size": "小市值",
}

FACTOR_CATEGORY: dict[str, str] = {
    "ep": "价值",
    "bp": "价值",
    "roe": "质量",
    "mom_12_1": "动量",
    "rev_1m": "反转",
    "lowvol": "低波",
    "lowturn": "流动性",
    "size": "规模",
}

BUILTIN_FACTORS: tuple[str, ...] = ("ep", "bp", "roe", "mom_12_1", "rev_1m", "lowvol", "lowturn", "size")


def build_factors(
    panel: FactorPanelLike,
    dates: pd.DatetimeIndex,
    *,
    how: Literal["ann", "deadline", "report"] = "ann",
) -> dict[str, pd.DataFrame]:
    """在调仓日计算 8 个内置原始因子（方向统一为越大越好，未做截面预处理）。"""
    cal = panel.dates
    pos = cal.get_indexer(dates)
    px = panel.adj_close.ffill()

    def _at(df: pd.DataFrame, lag: int = 0) -> pd.DataFrame:
        idx = pos - lag
        out = df.iloc[np.clip(idx, 0, None)].set_axis(dates)
        return out.where(pd.Series(idx >= 0, index=dates), axis=0)

    pit = pit_merge(panel, dates, ["net_profit_ttm", "equity"], how=how)
    tmc = _at(panel.total_mcap)
    equity = pit["equity"]
    pos_equity = equity.where(equity > 0)
    mcap_at = _at(panel.mcap)
    log_mcap = pd.DataFrame(np.log(mcap_at.to_numpy(dtype=float)), index=mcap_at.index, columns=mcap_at.columns)

    return {
        "ep": pit["net_profit_ttm"] / tmc,
        "bp": pos_equity / tmc,
        "roe": pit["net_profit_ttm"] / pos_equity,
        "mom_12_1": _at(px, 21) / _at(px, 252) - 1.0,
        "rev_1m": -(_at(px, 0) / _at(px, 21) - 1.0),
        "lowvol": -_at(panel.daily_ret.rolling(60, min_periods=40).std()),
        "lowturn": -_at(panel.turnover.rolling(20, min_periods=10).mean()),
        "size": -log_mcap,
    }

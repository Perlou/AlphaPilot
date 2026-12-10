"""单因子 TopN 与分层回测工具（供 M2 `backtest.run` 工具调用，quant-core.md §11）。"""

import pandas as pd

from alphapilot.quant.backtest.monthly import BacktestResult, MonthlyBacktester
from alphapilot.quant.portfolio.construct import TopNPortfolio
from alphapilot.quant.rules.costs import CostModel
from alphapilot.quant.stats.ic import quantile_returns


def factor_topn_backtest(
    factor: pd.DataFrame,
    period_ret: pd.DataFrame,
    sellable: pd.DataFrame | None = None,
    *,
    n_top: int = 30,
    max_turnover: float = 1.0,
    cost: CostModel | None = None,
) -> BacktestResult:
    """用单因子值作为打分运行 TopN 定期调仓回测（窗口校验位于 tools 层，内核只按传入区间计算）。"""
    constructor = TopNPortfolio(n_top=n_top, max_weight=max(0.10, 1.0 / n_top), max_turnover=max_turnover)
    bt = MonthlyBacktester(period_ret, constructor, cost_model=cost or CostModel(), sellable=sellable)
    return bt.run(factor)


def factor_quantile_backtest(
    factor: pd.DataFrame,
    period_ret: pd.DataFrame,
    *,
    n_quantiles: int = 5,
    min_obs: int = 30,
) -> pd.DataFrame:
    """单因子等权分层回测（返回 1..n_quantiles 与 long_short 列）。"""
    return quantile_returns(factor, period_ret, n_groups=n_quantiles, min_obs=min_obs)

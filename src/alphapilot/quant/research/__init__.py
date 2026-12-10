"""研究编排、样本切分、时间口径与试验日志子包。"""

from alphapilot.quant.research.context import BENCH_LABELS, RF_ANNUAL_DEFAULT, ResearchContext, StrategyRun
from alphapilot.quant.research.splits import SampleSplit, Window, label_safe, make_split, qtc09_split, signal_dates
from alphapilot.quant.research.study import Study, default_grid, run_grid, run_study, select_best, yearly_table
from alphapilot.quant.research.timing import (
    bench_period_returns,
    exec_price,
    forward_returns,
    month_ends,
    period_returns,
    rebalance_dates,
)
from alphapilot.quant.research.trial_log import JsonlTrialLog, TrialSink

__all__ = [
    "BENCH_LABELS",
    "RF_ANNUAL_DEFAULT",
    "JsonlTrialLog",
    "ResearchContext",
    "SampleSplit",
    "StrategyRun",
    "Study",
    "TrialSink",
    "Window",
    "bench_period_returns",
    "default_grid",
    "exec_price",
    "forward_returns",
    "label_safe",
    "make_split",
    "month_ends",
    "period_returns",
    "qtc09_split",
    "rebalance_dates",
    "run_grid",
    "run_study",
    "select_best",
    "signal_dates",
    "yearly_table",
]

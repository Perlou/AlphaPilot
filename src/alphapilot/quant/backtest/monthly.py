"""定期调仓组合回测（迁移自 mini_quant/backtest/engine.py，对月频/周频通用）。"""

from dataclasses import dataclass, field
from datetime import date
from typing import cast

import pandas as pd

from alphapilot.quant.portfolio.construct import TopNPortfolio, drift_weights
from alphapilot.quant.rules.costs import CostModel, cost_rates


@dataclass
class BacktestResult:
    """组合回测结果：周期明细表、各期目标权重与带符号调仓变化。"""

    frame: pd.DataFrame  # index = 调仓日；gross / cost / net / turnover / n_hold
    weights: dict[pd.Timestamp, pd.Series] = field(default_factory=dict)
    trades: dict[pd.Timestamp, pd.Series] = field(default_factory=dict)

    def returns(
        self,
        col: str = "net",
        start: date | pd.Timestamp | str | None = None,
        end: date | pd.Timestamp | str | None = None,
    ) -> pd.Series:
        s = self.frame[col]
        lo = pd.Timestamp(start) if start is not None else None
        hi = pd.Timestamp(end) if end is not None else None
        return s.loc[lo:hi]

    def nav(self, col: str = "net") -> pd.Series:
        return (1.0 + self.frame[col].fillna(0.0)).cumprod().rename("nav")


class MonthlyBacktester:
    """定期调仓组合回测引擎（与执行层共用同一 TopNPortfolio 构造器）。"""

    def __init__(  # noqa: PLR0917
        self,
        period_ret: pd.DataFrame,
        constructor: TopNPortfolio,
        cost_model: CostModel | None = None,
        sellable: pd.DataFrame | None = None,
        cost_multiplier: float = 1.0,
        vol: pd.DataFrame | None = None,
    ) -> None:
        self.period_ret = period_ret
        self.constructor = constructor
        self.cost = cost_model or CostModel()
        self.sellable = sellable
        self.cost_multiplier = cost_multiplier
        self.vol = vol

    def run(
        self,
        scores: pd.DataFrame,
        start: date | pd.Timestamp | str | None = None,
        end: date | pd.Timestamp | str | None = None,
    ) -> BacktestResult:
        dates = pd.DatetimeIndex(scores.index)
        if start is not None:
            dates = dates[dates >= pd.Timestamp(start)]
        if end is not None:
            dates = dates[dates <= pd.Timestamp(end)]
        current = pd.Series(dtype=float)
        rows: dict[pd.Timestamp, dict[str, float | int]] = {}
        weights: dict[pd.Timestamp, pd.Series] = {}
        trades: dict[pd.Timestamp, pd.Series] = {}

        for raw_d in dates:
            d = pd.Timestamp(raw_d)
            r = cast(pd.Series, self.period_ret.loc[d])
            if int(r.notna().sum()) == 0:
                break
            sell_mask = cast(pd.Series, self.sellable.loc[d]) if self.sellable is not None else None
            vol_s = cast(pd.Series, self.vol.loc[d]) if self.vol is not None else None
            score_row = cast(pd.Series, scores.loc[d])
            target = self.constructor.target_weights(score_row, current, sellable=sell_mask, vol=vol_s)
            idx = target.index.union(current.index)
            delta = target.reindex(idx, fill_value=0.0) - current.reindex(idx, fill_value=0.0)
            buy_rate, sell_rate = cost_rates(self.cost, d)
            buy = float(delta.clip(lower=0.0).sum())
            sell = float((-delta).clip(lower=0.0).sum())
            cost = (buy * buy_rate + sell * sell_rate) * self.cost_multiplier
            rr: pd.Series = r.reindex(target.index).fillna(0.0)
            gross = float((target * rr).sum())
            rows[d] = {
                "gross": gross,
                "cost": cost,
                "net": gross - cost,
                "turnover": (buy + sell) / 2.0,
                "n_hold": int((target > 1e-9).sum()),
            }
            weights[d] = target
            trades[d] = delta[delta.abs() > 1e-12]
            current = drift_weights(target, rr)

        return BacktestResult(pd.DataFrame(rows).T, weights, trades)

"""研究上下文 ResearchContext 与单次策略运行结果 StrategyRun（迁移自 mini_quant/research.py）。"""

from dataclasses import dataclass
from datetime import date
from typing import Any, Final, Literal

import pandas as pd

from alphapilot.quant.backtest.metrics import perf_summary
from alphapilot.quant.backtest.monthly import BacktestResult, MonthlyBacktester
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.contracts import PanelDataSourceLike
from alphapilot.quant.factors.engine import RegistryFactorEngine
from alphapilot.quant.factors.registry import FactorRegistry, default_registry
from alphapilot.quant.models.rolling import RollingTrainer
from alphapilot.quant.models.zoo import make_labels, make_model
from alphapilot.quant.portfolio.construct import TopNPortfolio
from alphapilot.quant.rules.costs import CostModel
from alphapilot.quant.stats.ic import rank_ic_series

RF_ANNUAL_DEFAULT: Final[float] = 0.02
BENCH_LABELS: Final[dict[str, str]] = {"ew_universe": "股票池等权", "hs300": "沪深300", "zz500": "中证500"}


@dataclass
class StrategyRun:
    """单次策略回测结果封装。"""

    cfg: StrategyConfig
    bt: BacktestResult
    scores: pd.DataFrame
    versions: pd.DataFrame
    bench: pd.DataFrame
    rf_annual: float = RF_ANNUAL_DEFAULT

    @property
    def frame(self) -> pd.DataFrame:
        return self.bt.frame

    def _slice(self, s: pd.Series, period: Literal["all", "is", "oos"]) -> pd.Series:
        if period == "is":
            return s.loc[pd.Timestamp(self.cfg.is_start) : pd.Timestamp(self.cfg.is_end)]
        if period == "oos":
            return s.loc[pd.Timestamp(self.cfg.oos_start) : pd.Timestamp(self.cfg.oos_end)]
        return s

    def net(self, period: Literal["all", "is", "oos"] = "all") -> pd.Series:
        return self._slice(self.frame["net"], period)

    def gross(self, period: Literal["all", "is", "oos"] = "all") -> pd.Series:
        return self._slice(self.frame["gross"], period)

    def bench_ret(self, name: str = "ew_universe", period: Literal["all", "is", "oos"] = "all") -> pd.Series:
        return self._slice(self.bench[name].reindex(self.frame.index), period)

    def excess(self, name: str = "ew_universe", period: Literal["all", "is", "oos"] = "all") -> pd.Series:
        return (self.net(period) - self.bench_ret(name, period)).rename("excess")

    def summary(
        self,
        period: Literal["all", "is", "oos"] = "all",
        bench: str = "ew_universe",
    ) -> dict[str, Any]:
        s = perf_summary(self.net(period), self.bench_ret(bench, period), rf_annual=self.rf_annual)
        to = self._slice(self.frame["turnover"], period)
        cost = self._slice(self.frame["cost"], period)
        mean_to = float(to.mean()) if len(to) else float("nan")
        s["monthly_turnover"] = mean_to
        s["annual_turnover"] = mean_to * 12.0
        s["annual_cost"] = float(cost.mean()) * 12.0 if len(cost) else float("nan")
        return s


class ResearchContext:
    """单次研究会话共享上下文：一次计算调仓日、持有期收益、可交易性、基准与缓存。"""

    def __init__(
        self,
        source: PanelDataSourceLike,
        *,
        registry: FactorRegistry | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> None:
        self.source = source
        self.registry = registry if registry is not None else default_registry()
        self.dates = source.rebalance_dates(start=start, end=end)
        self.period_ret = source.period_returns(self.dates)
        self.status = source.tradable(self.dates)
        self.sellable = source.sellable(self.dates)
        self.labels = make_labels(self.period_ret.where(self.status["all"]))
        self.bench = pd.DataFrame(
            {
                "ew_universe": source.ew_universe_returns(self.dates),
                "hs300": source.bench_returns(self.dates, "hs300"),
                "zz500": source.bench_returns(self.dates, "zz500"),
            }
        )
        p = source.panel
        self.vol = p.daily_ret.rolling(60, min_periods=40).std().reindex(self.dates)
        self.adv = p.amount.rolling(20, min_periods=10).mean().reindex(self.dates)
        self._engines: dict[tuple[tuple[str, ...], bool], RegistryFactorEngine] = {}
        self._scores: dict[tuple[object, ...], tuple[pd.DataFrame, pd.DataFrame]] = {}

    def engine(self, cfg: StrategyConfig) -> RegistryFactorEngine:
        key = (cfg.factors, cfg.neutralize)
        if key not in self._engines:
            self._engines[key] = RegistryFactorEngine(
                self.source,
                cfg.factors,
                neutralize=cfg.neutralize,
                registry=self.registry,
            )
        return self._engines[key]

    def factor_long(self, cfg: StrategyConfig) -> pd.DataFrame:
        return self.engine(cfg).long_frame(self.dates)

    def scores(self, cfg: StrategyConfig) -> tuple[pd.DataFrame, pd.DataFrame]:
        key = cfg.model_key()
        if key not in self._scores:
            trainer = RollingTrainer(
                lambda: make_model(cfg.model, cfg.seed),
                window=cfg.train_window,
                min_train=cfg.min_train,
                retrain_every=cfg.retrain_every,
            )
            sc = trainer.run(self.factor_long(cfg), self.labels, self.dates)
            self._scores[key] = (sc, trainer.versions_frame())
        return self._scores[key]

    def backtest(
        self,
        cfg: StrategyConfig,
        scores: pd.DataFrame,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
    ) -> BacktestResult:
        constructor = TopNPortfolio(cfg.n_top, cfg.max_weight, cfg.max_turnover, cfg.weighting)
        bt = MonthlyBacktester(
            self.period_ret,
            constructor,
            CostModel(slippage=cfg.slippage),
            sellable=self.sellable,
            cost_multiplier=cfg.cost_multiplier,
            vol=self.vol,
        )
        return bt.run(scores, start=start or cfg.is_start, end=end or cfg.oos_end)

    def run(
        self,
        cfg: StrategyConfig,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
    ) -> StrategyRun:
        scores, versions = self.scores(cfg)
        eff_start = pd.Timestamp(start or cfg.is_start)
        elig = self.dates[self.dates >= eff_start]
        if len(elig) == 0:
            raise ValueError(f"区间起点 {eff_start.date()} 之后无调仓日")
        first = elig[0]
        if first not in scores.index:
            raise ValueError(f"{cfg.model} 在首个调仓日 {first.date()} 尚无打分，请调小 min_train")
        bt = self.backtest(cfg, scores, start=start or cfg.is_start, end=end or cfg.oos_end)
        return StrategyRun(cfg=cfg, bt=bt, scores=scores, versions=versions, bench=self.bench)

    def score_ic(self, scores: pd.DataFrame) -> pd.Series:
        return rank_ic_series(scores, self.period_ret)

"""5 步每日流水线：数据更新 → 因子 → 模型 → 组合 → 调仓指令（迁移自 mini_quant/pipeline.py，修复 K7）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any, cast

import pandas as pd

from alphapilot.core.errors import PipelineError
from alphapilot.data.panel import PanelDataSource
from alphapilot.pipeline.contracts import (
    DataSource,
    FactorEngine,
    Model,
    OrderPlanner,
    PipelineResult,
    PortfolioConstructor,
    RebalanceOrder,
    StepLog,
    check,
    validate_factor_frame,
    validate_orders,
    validate_scores,
    validate_weights,
)
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.factors.engine import RegistryFactorEngine
from alphapilot.quant.factors.registry import FactorRegistry, default_registry
from alphapilot.quant.models.rolling import training_dates, training_set
from alphapilot.quant.models.zoo import make_labels, make_model
from alphapilot.quant.portfolio.construct import TopNPortfolio, one_way_turnover
from alphapilot.quant.portfolio.orders import LotOrderPlanner
from alphapilot.quant.portfolio.orders import lot_ok as default_lot_ok
from alphapilot.quant.rules.costs import CostModel


class DailyPipeline:
    """按顺序执行、每步校验、失败即停的 5 步调仓流水线（支持 completed_steps 断点重入）。"""

    STEPS: tuple[str, ...] = ("data", "factors", "model", "portfolio", "orders")

    def __init__(
        self,
        data: DataSource,
        factors: FactorEngine,
        model: Model,
        portfolio: PortfolioConstructor,
        planner: OrderPlanner,
        *,
        n_top: int,
        max_weight: float,
        max_turnover: float = 1.0,
        training_data: Callable[[pd.Timestamp], tuple[pd.DataFrame, pd.Series]] | None = None,
        sellable: Callable[[pd.Timestamp], pd.Series] | None = None,
        lot_ok: Callable[[RebalanceOrder], bool] = default_lot_ok,
        min_coverage: float = 0.8,
        price_lookback_days: int = 30,
        completed_steps: Mapping[str, Any] | None = None,
        on_step: Callable[[StepLog], None] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.data = data
        self.factors = factors
        self.model = model
        self.portfolio = portfolio
        self.planner = planner
        self.n_top = n_top
        self.max_weight = max_weight
        self.max_turnover = max_turnover
        self.training_data = training_data
        self.sellable = sellable
        self.lot_ok = lot_ok
        self.min_coverage = min_coverage
        self.price_lookback_days = price_lookback_days
        self.completed_steps = dict(completed_steps) if completed_steps is not None else {}
        self.on_step = on_step
        self.log = log or (lambda _msg: None)
        self.steps: list[StepLog] = []

    def _emit_step(self, step: StepLog) -> None:
        self.steps.append(step)
        if self.on_step is not None:
            self.on_step(step)

    def _step(self, name: str, fn: Callable[[], tuple[Any, str]]) -> Any:
        if name in self.completed_steps:
            step = StepLog(name, "SKIP", 0.0, "重入跳过：复用已完成步骤产物")
            self._emit_step(step)
            return self.completed_steps[name]

        t0 = time.perf_counter()
        try:
            out, detail = fn()
        except PipelineError as exc:
            self._emit_step(StepLog(name, "FAIL", time.perf_counter() - t0, str(exc)))
            self.log(f"{name} 失败：{exc}")
            idx = self.STEPS.index(name)
            for rest in self.STEPS[idx + 1 :]:
                self._emit_step(StepLog(rest, "SKIP", 0.0, "上游失败，未执行"))
            exc.steps = list(self.steps)
            raise
        self._emit_step(StepLog(name, "OK", time.perf_counter() - t0, detail))
        self.log(f"{name}：{detail}")
        return out

    def run(  # noqa: PLR0915
        self,
        trade_date: date | pd.Timestamp | str,
        current_shares: pd.Series | None = None,
        cash: float = 0.0,
    ) -> PipelineResult:
        self.steps = []
        shares = (current_shares if current_shares is not None else pd.Series(dtype="int64")).astype("int64")
        shares = shares[shares > 0]
        expected = pd.Timestamp(trade_date)

        def s1() -> tuple[tuple[pd.Timestamp, pd.Series], str]:
            as_of = self.data.update(end=str(expected.date()))
            check(as_of == expected, f"数据只更新到 {as_of.date()}，预期 {expected.date()}：可能数据源未更新")
            px = self.data.load_prices(
                str((as_of - pd.Timedelta(days=self.price_lookback_days)).date()),
                str(as_of.date()),
            )
            check(not px.empty and px.index[-1] == as_of, f"{as_of.date()} 无行情数据")
            today = px.iloc[-1]
            cov = float(today.notna().mean())
            check(cov >= self.min_coverage, f"{as_of.date()} 行情覆盖率 {cov:.0%} 过低")
            prices = px.ffill().iloc[-1]
            missing = shares.index.difference(prices.dropna().index)
            check(missing.empty, f"持仓 {list(missing)} 没有任何可用价格，无法估值")
            return (as_of, prices), f"数据日期 {as_of.date()}，行情覆盖率 {cov:.0%}"

        as_of, prices = self._step("data", s1)

        def s2() -> tuple[pd.DataFrame, str]:
            x = self.factors.compute(as_of)
            non_empty = x.dropna(how="all")
            validate_factor_frame(non_empty, self.min_coverage)
            check(non_empty.shape[0] >= self.min_coverage * len(x), "可打分股票占比过低")
            return x, f"{x.shape[0]} 只股票 × {x.shape[1]} 个因子，有效 {non_empty.shape[0]} 只"

        x_frame = self._step("factors", s2)

        def s3() -> tuple[pd.Series, str]:
            detail = "使用已训练模型"
            if self.training_data is not None:
                x_tr, y_tr = self.training_data(as_of)
                check(len(y_tr) > 0, "训练集为空：历史标签不足")
                self.model.fit(x_tr, y_tr)
                dates: list[Any] = list(x_tr.index.get_level_values(0)) if isinstance(x_tr.index, pd.MultiIndex) else []
                span = f"{pd.Timestamp(min(dates)).date()}~{pd.Timestamp(max(dates)).date()}" if len(dates) else ""
                detail = f"训练样本 {len(y_tr)}（标签期 {span}）"
            scores = self.model.predict(x_frame)
            validate_scores(scores, self.n_top)
            return scores, f"{detail}；分数标准差 {float(scores.std()):.3f}"

        scores = self._step("model", s3)

        held_value = float((shares * prices.reindex(shares.index)).sum())
        equity = cash + held_value
        current_w = (shares * prices.reindex(shares.index) / equity) if equity > 0.0 else pd.Series(dtype=float)

        def s4() -> tuple[tuple[pd.Series, float], str]:
            check(equity > 0.0, "账户权益为 0")
            if self.sellable is not None:
                target = self.portfolio.target_weights(scores, current_w, sellable=self.sellable(as_of))  # type: ignore[call-arg]
            else:
                target = self.portfolio.target_weights(scores, current_w)
            validate_weights(target, self.max_weight)
            cw_sum = float(current_w.sum())
            cw = current_w / cw_sum if cw_sum > 0.0 else current_w
            to = one_way_turnover(target, cw)
            if cw_sum >= 0.5:
                check(to <= self.max_turnover + 1e-6, f"单边换手 {to:.1%} 超过上限 {self.max_turnover:.0%}")
            kind = "单边换手" if cw_sum >= 0.5 else "建仓（不受换手上限约束），单边换手"
            return (target, to), f"持仓 {len(target)} 只，最大权重 {float(target.max()):.2%}，{kind} {to:.1%}"

        target, turnover = self._step("portfolio", s4)

        def s5() -> tuple[list[RebalanceOrder], str]:
            orders = self.planner.plan(target, shares, prices, equity)
            validate_orders(orders, self.lot_ok, cash)
            n_buy = sum(o.side == "BUY" for o in orders)
            return orders, f"{len(orders)} 条指令（卖 {len(orders) - n_buy} / 买 {n_buy}）"

        orders = self._step("orders", s5)
        return PipelineResult(
            as_of=as_of,
            orders=orders,
            target=target,
            scores=scores,
            factors=x_frame,
            current_weights=current_w,
            prices=prices,
            equity=equity,
            steps=list(self.steps),
            skipped=list(getattr(self.planner, "skipped", [])),
            info={"turnover": turnover},
        )


def build_daily_pipeline(
    cfg: StrategyConfig,
    source: PanelDataSource,
    *,
    registry: FactorRegistry | None = None,
    completed_steps: Mapping[str, Any] | None = None,
    on_step: Callable[[StepLog], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> DailyPipeline:
    """用真实组件装配 5 步流水线（K7 修复：调仓日覆盖完整面板日历，不写死 2019–2024）。"""
    reg = registry if registry is not None else default_registry()
    engine = RegistryFactorEngine(source, cfg.factors, neutralize=cfg.neutralize, registry=reg)
    cal = source.calendar
    rebal = source.rebalance_dates(start=str(cal[0].date()), end=str(cal[-1].date()))

    def _training_data(as_of: pd.Timestamp) -> tuple[pd.DataFrame, pd.Series]:
        tr = training_dates(rebal, as_of, cfg.train_window)
        check(len(tr) >= cfg.min_train, f"可用标签只有 {len(tr)} 期，少于 {cfg.min_train} 期")
        labels = make_labels(source.period_returns(rebal).where(source.tradable(rebal)["all"]))
        return training_set(engine.long_frame(rebal), labels, tr)

    def _sellable(as_of: pd.Timestamp) -> pd.Series:
        dates = rebal if as_of in rebal else pd.DatetimeIndex([as_of])
        return cast(pd.Series, source.sellable(dates).loc[as_of])

    return DailyPipeline(
        source,
        engine,
        make_model(cfg.model, cfg.seed),
        TopNPortfolio(cfg.n_top, cfg.max_weight, cfg.max_turnover, cfg.weighting),
        LotOrderPlanner(CostModel(slippage=cfg.slippage), cfg.min_order_value),
        n_top=cfg.n_top,
        max_weight=cfg.max_weight,
        max_turnover=cfg.max_turnover,
        training_data=_training_data if cfg.model != "equal" else None,
        sellable=_sellable,
        completed_steps=completed_steps,
        on_step=on_step,
        log=log,
    )

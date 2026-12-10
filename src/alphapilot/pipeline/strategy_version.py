"""策略版本加载、7 步每日编排 run_daily 与历史回放 replay（quant-core.md §14）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from typing import Literal

import pandas as pd

from alphapilot.core.errors import SyntheticDataForbidden
from alphapilot.data.panel import FactorPanel, PanelDataSource
from alphapilot.pipeline.contracts import InMemoryPipelineStore, PipelineResult, PipelineStore, StepLog
from alphapilot.pipeline.daily import build_daily_pipeline
from alphapilot.pipeline.executor import ExecutionReport, PaperExecutor, build_market
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.dsl.compile import DslFactorRow, register_dsl_factors
from alphapilot.quant.factors.registry import FactorRegistry, default_registry
from alphapilot.quant.rules.costs import CostModel
from alphapilot.trading.contracts import from_exchange_symbol
from alphapilot.trading.gateways.paper import PaperState
from alphapilot.trading.risk import RiskEngine


@dataclass(frozen=True)
class BuiltinFactorRow:
    """策略版本中引用的内置因子条目。"""

    name: str


@dataclass(frozen=True)
class StrategyVersionSpec:
    """不可变策略版本规格（绑定因子集与策略配置）。"""

    id: str
    seq: int
    factor_set: tuple[DslFactorRow | BuiltinFactorRow, ...]
    config: StrategyConfig
    config_hash: str
    effective_from: date


@dataclass
class DailyOutcome:
    """7 步每日流水线完整产出（1–5 信号订单 + 6 执行 + 7 对账与新状态）。"""

    run_id: str
    trade_date: date
    exec_date: date | None
    status: Literal["succeeded", "failed", "skipped_kill_switch"]
    pipeline_result: PipelineResult | None
    execution_report: ExecutionReport | None
    next_state: PaperState
    steps: list[StepLog]


def load_factor_set(sv: StrategyVersionSpec) -> FactorRegistry:
    """从不可变 StrategyVersionSpec 重建本次运行专用的 FactorRegistry（无全局单例）。"""
    reg = default_registry()
    dsl_rows = [item for item in sv.factor_set if isinstance(item, DslFactorRow)]
    if dsl_rows:
        register_dsl_factors(reg, dsl_rows)
    return reg


def run_daily(
    sv: StrategyVersionSpec,
    *,
    mode: Literal["forward", "replay"],
    trade_date: date,
    panel: FactorPanel,
    state: PaperState,
    store: PipelineStore | None = None,
    on_step: Callable[[StepLog], None] | None = None,
) -> DailyOutcome:
    """执行完整 7 步每日流程：1-5 调仓决策 + 6 PaperExecutor 执行 + 7 对账与 Kill-Switch。

    - forward 模式禁止合成数据（SyntheticDataForbidden）；
    - 若账户已处于 Kill-Switch 状态，直接返回 skipped_kill_switch；
    - 对账不一致时确定性触发 RiskEngine.halt()，绝不经过 LLM（R7）。
    """
    if mode == "forward" and panel.is_synthetic:
        raise SyntheticDataForbidden("forward 每日流水线禁止在合成数据快照上运行")

    p_store = store if store is not None else InMemoryPipelineStore()
    run_key = f"{mode}:{sv.id}:{state.account_id}:{trade_date.isoformat()}"
    run_id = p_store.create_run(run_key, {"mode": mode, "sv_id": sv.id, "trade_date": trade_date.isoformat()})
    steps: list[StepLog] = []

    def _record_step(step: StepLog) -> None:
        steps.append(step)
        p_store.save_step(run_id, step)
        if on_step is not None:
            on_step(step)

    if state.risk.halted:
        step = StepLog("kill_switch_check", "SKIP", 0.0, f"账户已暂停：{state.risk.halt_reason}")
        _record_step(step)
        p_store.finish_run(run_id, "skipped_kill_switch", {"reason": state.risk.halt_reason})
        return DailyOutcome(
            run_id=run_id,
            trade_date=trade_date,
            exec_date=None,
            status="skipped_kill_switch",
            pipeline_result=None,
            execution_report=None,
            next_state=state,
            steps=steps,
        )

    source = PanelDataSource(panel)
    registry = load_factor_set(sv)
    completed = p_store.get_completed_steps(run_id)
    pipe = build_daily_pipeline(sv.config, source, registry=registry, completed_steps=completed, on_step=_record_step)

    cur_shares = pd.Series(
        {from_exchange_symbol(p.symbol): int(p.volume) for p in state.positions if p.volume > 0},
        dtype="int64",
    )
    pipe_res = pipe.run(trade_date, current_shares=cur_shares, cash=state.cash)

    # 第 6 步：在次一交易日开盘执行
    t0 = time.perf_counter()
    exec_ts = source.next_trading_day(trade_date)
    codes = sorted({o.symbol for o in pipe_res.orders} | set(cur_shares.index.astype(str)))
    market = build_market(source, exec_ts, codes)
    executor = PaperExecutor(
        initial_cash=state.cash,
        cost_model=CostModel(slippage=sv.config.slippage),
        risk_state=state.risk,
    )
    executor.exchange.positions.load(state.positions)
    exec_report = executor.execute(
        pipe_res.orders,
        market,
        trade_date=exec_ts,
        pipeline_run_id=run_id,
    )
    filled_shares = int(exec_report.fills["filled"].sum()) if len(exec_report.fills) else 0
    _record_step(
        StepLog(
            "execute",
            "OK",
            time.perf_counter() - t0,
            f"执行日 {exec_ts.date()}，成交 {filled_shares} 股",
        )
    )

    # 第 7 步：对账；不一致时确定性触发 Kill-Switch
    t1 = time.perf_counter()
    next_risk = executor.risk_state
    if not exec_report.reconciled:
        risk_engine = RiskEngine(initial_state=next_risk)
        risk_engine.halt(
            f"对账不一致：pos_diffs={len(exec_report.position_diffs)}, cash_diff={exec_report.cash_diff:.4f}",
            notify=False,
        )
        next_risk = risk_engine.snapshot_state()
        _record_step(StepLog("reconcile", "FAIL", time.perf_counter() - t1, next_risk.halt_reason))
        status_final: Literal["succeeded", "failed"] = "failed"
    else:
        _record_step(StepLog("reconcile", "OK", time.perf_counter() - t1, "持仓与资金对账一致"))
        status_final = "succeeded"

    next_state = PaperState(
        account_id=state.account_id,
        trade_date=exec_ts.date(),
        cash=executor.cash(),
        positions=executor.exchange.query_positions(),
        risk=next_risk,
    )
    p_store.finish_run(run_id, status_final, {"exec_date": exec_ts.date().isoformat(), "cash": next_state.cash})
    return DailyOutcome(
        run_id=run_id,
        trade_date=trade_date,
        exec_date=exec_ts.date(),
        status=status_final,
        pipeline_result=pipe_res,
        execution_report=exec_report,
        next_state=next_state,
        steps=steps,
    )


def replay(
    sv: StrategyVersionSpec,
    dates: list[date],
    *,
    panel: FactorPanel,
    initial_state: PaperState,
    store: PipelineStore | None = None,
) -> Iterator[DailyOutcome]:
    """按给定调仓日序列逐日回放模拟盘（窗口校验由上层 CLI / services 完成）。"""
    state = initial_state
    for td in dates:
        outcome = run_daily(sv, mode="replay", trade_date=td, panel=panel, state=state, store=store)
        state = outcome.next_state
        yield outcome

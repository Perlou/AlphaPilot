"""Agent 测试装置（Harness）与植入信号 / 零信号合成面板工厂（testing-and-evals.md §5.1）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from alphapilot.agents.common import NodeDeps, assert_no_leak
from alphapilot.agents.research import (
    CriticThresholds,
    ResearchCfg,
    ResearchSplit,
    ResumePayload,
    TrialBudget,
    build_research_graph,
    initial_research_state,
)
from alphapilot.core.clock import FrozenClock
from alphapilot.core.ids import new_id
from alphapilot.data.panel import FactorPanel
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.llm import (
    Accounting,
    FakeProvider,
    FakeScript,
    InMemoryAccountingStore,
    LLMCache,
    LLMConfig,
    LLMRouter,
    RecordedRequest,
    load_llm_config,
)
from alphapilot.quant.research.splits import SampleSplit, qtc09_split
from alphapilot.services.approvals import InMemoryApprovalService
from alphapilot.tools import Actor, InMemoryStores, InProcessGateway, build_default_registry


class _EventBridge:
    def __init__(self, stores: InMemoryStores) -> None:
        self._stores = stores

    def emit(self, *, run_id: str | None, node: str, event_type: str, payload: dict[str, Any]) -> None:
        self._stores.events.emit(run_id=run_id or "", node=node, event_type=event_type, payload=payload)


def make_planted_panel(
    *,
    n_stocks: int = 60,
    n_days: int = 1200,
    seed: int = 101,
    plant_lowvol: bool = True,
    plant_lowturn: bool = False,
    kappa_vol: float = 0.08,
    kappa_turn: float = 0.20,
) -> FactorPanel:
    """基于 synthetic_panel 构造带强植入信号（或纯零信号）的 FactorPanel，日期完整覆盖 qtc09 IS + HOLDOUT。"""
    _ = n_days
    base = synthetic_panel(n=n_stocks, seed=seed)
    dates = base.dates
    codes = list(base.codes)
    n_t = len(dates)
    n_s = len(codes)

    rng = np.random.default_rng(seed)
    if plant_lowvol or plant_lowturn:
        base_sigma = rng.uniform(0.008, 0.032, size=n_s)
        base_turn = rng.uniform(0.005, 0.05, size=n_s)
        beta = rng.uniform(0.7, 1.3, size=n_s)
    else:
        # 零信号纯噪声面板：同方差零均值噪声，确保任意因子真实 IC = 0
        base_sigma = np.full(n_s, 0.015)
        base_turn = np.full(n_s, 0.02)
        beta = np.ones(n_s)

    mkt = rng.normal(0.0, 0.010, size=n_t)
    eps = rng.normal(0.0, 1.0, size=(n_t, n_s))
    turn_arr = np.clip(base_turn[None, :] * np.exp(rng.normal(0.0, 0.12, size=(n_t, n_s))), 0.001, 0.25)

    ret_arr = beta[None, :] * mkt[:, None] + base_sigma[None, :] * eps
    if plant_lowvol:
        sig_vol = -(base_sigma - base_sigma.mean()) / (base_sigma.std() + 1e-12)
        ret_arr = ret_arr + 0.012 * kappa_vol * sig_vol[None, :]
    if plant_lowturn:
        sig_turn = -(turn_arr - turn_arr.mean(axis=1, keepdims=True)) / (turn_arr.std(axis=1, keepdims=True) + 1e-12)
        # 用 t-1 的换手信号驱动 t 日收益，避免前视偏差
        ret_arr[1:] = ret_arr[1:] + 0.012 * kappa_turn * sig_turn[:-1]

    ret_arr = np.clip(ret_arr, -0.095, 0.095)
    close_arr = 10.0 * np.cumprod(1.0 + ret_arr, axis=0)
    open_arr = close_arr / (1.0 + ret_arr * 0.5)
    high_arr = np.maximum(open_arr, close_arr) * 1.01
    low_arr = np.minimum(open_arr, close_arr) * 0.99
    float_sh = base.float_shares.to_numpy(dtype=float)
    vol_arr = np.maximum(100.0, turn_arr * float_sh)
    amt_arr = vol_arr * close_arr

    return FactorPanel(
        open=pd.DataFrame(open_arr, index=dates, columns=codes),
        high=pd.DataFrame(high_arr, index=dates, columns=codes),
        low=pd.DataFrame(low_arr, index=dates, columns=codes),
        close=pd.DataFrame(close_arr, index=dates, columns=codes),
        adj_factor=pd.DataFrame(1.0, index=dates, columns=codes),
        volume=pd.DataFrame(vol_arr, index=dates, columns=codes),
        amount=pd.DataFrame(amt_arr, index=dates, columns=codes),
        float_shares=base.float_shares.copy(),
        total_shares=base.total_shares.copy(),
        info=base.info.copy(),
        fin=base.fin.copy(),
        bench=base.bench.copy(),
        is_synthetic=True,
        notes=list(base.notes),
        snapshot_id=f"snap_agent_{seed}",
    )


def compliant_report_draft(title: str = "合规量化研究报告") -> dict[str, Any]:
    """返回 100% 合规（只含文字与占位符）的 ReportDraft 字典。"""
    return {
        "title": title,
        "sections": [
            {
                "id": "summary",
                "markdown": (
                    "本次研究共完成 {{run:self.n_trials}} 次样本内试验"
                    "（项目全局累计 {{ledger:global.n_trials}} 次），当前结论为 `{{run:self.outcome}}`。"
                ),
            },
            {
                "id": "setup",
                "markdown": (
                    "数据快照 `{{snapshot:self.id}}`（股票数 {{snapshot:self.n_symbols}}，"
                    "合成数据：{{snapshot:self.is_synthetic}}），持有期 {{cfg:self.horizon}} 交易日。"
                ),
            },
            {"id": "hypotheses", "markdown": "本轮假设围绕给定研究目标提出，详见试验与未通过假设表格。"},
            {"id": "trials", "markdown": "{{table:trials}}"},
            {"id": "candidates", "markdown": "{{table:candidates}}"},
            {"id": "holdout", "markdown": "{{table:holdout}}"},
            {"id": "backtest", "markdown": "{{table:backtests}}"},
            {"id": "failed", "markdown": "{{table:failed_hypotheses}}"},
            {"id": "evidence", "markdown": "{{block:evidence}}"},
            {"id": "biases", "markdown": "{{block:known_biases}}"},
            {"id": "appendix", "markdown": "{{block:manifest}}"},
        ],
    }


@dataclass
class ResearchHarness:
    """封装 Research Graph + FakeLLM + MemorySaver + InMemoryStores + ApprovalService 的测试装置。"""

    graph: Any
    deps: NodeDeps
    stores: InMemoryStores
    router: LLMRouter
    accounting_store: InMemoryAccountingStore
    apv_service: InMemoryApprovalService
    providers: dict[str, FakeProvider]
    script: FakeScript
    checkpointer: MemorySaver
    split_obj: SampleSplit
    run_id: str = ""
    cfg: ResearchCfg | None = None

    @property
    def config(self) -> dict[str, Any]:
        return {"configurable": {"thread_id": self.run_id}}

    def _default_cfg(
        self,
        *,
        max_trials: int = 14,
        holdout_limit: int = 2,
        target_candidates: int = 2,
        max_plan_rounds: int = 1,
        llm_overrides: dict[str, str] | None = None,
    ) -> ResearchCfg:
        return ResearchCfg(
            snapshot_id=self.deps.snapshot_id,
            splits=ResearchSplit(
                split_id=self.split_obj.split_id,
                is_start=self.split_obj.is_start.isoformat(),
                is_end=self.split_obj.is_end.isoformat(),
                embargo_days=self.split_obj.embargo_days,
                holdout_start=self.split_obj.holdout_start.isoformat(),
                holdout_end=self.split_obj.holdout_end.isoformat(),
                holdout_window_id=self.split_obj.holdout_window_id,
                data_end=self.split_obj.data_end.isoformat(),
            ),
            horizon=5,
            sample_every=5,
            k_hypotheses=2,
            budget=TrialBudget(max_trials=max_trials, max_llm_usd=0.50, report_reserve_usd=0.05),
            holdout_limit=holdout_limit,
            target_candidates=target_candidates,
            max_variants_per_hypothesis=2,
            max_plan_rounds=max_plan_rounds,
            max_repairs=2,
            critic=CriticThresholds(),
            llm_overrides=dict(llm_overrides) if llm_overrides else {},
        )

    async def start(
        self,
        goal: str,
        *,
        cfg: ResearchCfg | None = None,
        run_id: str | None = None,
        max_trials: int = 14,
        holdout_limit: int = 2,
        target_candidates: int = 2,
        max_plan_rounds: int = 1,
        llm_overrides: dict[str, str] | None = None,
    ) -> Any:
        self.run_id = run_id or new_id("run")
        self.cfg = cfg or self._default_cfg(
            max_trials=max_trials,
            holdout_limit=holdout_limit,
            target_candidates=target_candidates,
            max_plan_rounds=max_plan_rounds,
            llm_overrides=llm_overrides,
        )
        self.stores.ledger.configure_run(self.run_id, max_trials=self.cfg.budget.max_trials)
        init = initial_research_state(run_id=self.run_id, goal=goal, cfg=self.cfg)
        await self.graph.ainvoke(init, config=self.config, durability="sync")
        return await self._record_interrupt_if_any()

    async def resume_after_crash(self, *, new_gateway: InProcessGateway | None = None) -> Any:
        """模拟 worker 进程崩溃重启：新建图对象但共用同一个 MemorySaver 与持久化存储，调用 ainvoke(None)。"""
        rebuilt_deps = NodeDeps(
            gateway=new_gateway or self.deps.gateway,
            router=self.router,
            stores=self.stores,
            services=self.deps.services,
            split_obj=self.split_obj,
            snapshot_id=self.deps.snapshot_id,
            llm_cfg=self.deps.llm_cfg,
            clock=self.deps.clock,
            known_biases=list(self.deps.known_biases),
            is_synthetic=self.deps.is_synthetic,
            n_symbols=self.deps.n_symbols,
            date_start=self.deps.date_start,
            date_end=self.deps.date_end,
            cutoff_override=self.deps.cutoff_override,
            _node_attempts=dict(self.deps._node_attempts),
        )
        self.deps = rebuilt_deps
        self.graph = build_research_graph(rebuilt_deps, checkpointer=self.checkpointer)
        await self.graph.ainvoke(None, config=self.config, durability="sync")
        return await self._record_interrupt_if_any()

    async def _record_interrupt_if_any(self) -> Any:
        snap = await self.graph.aget_state(self.config)
        if snap.interrupts:
            intr = snap.interrupts[0]
            val = dict(intr.value) if isinstance(intr.value, dict) else {}
            self.stores.events.emit(
                run_id=self.run_id,
                node=f"gate_{val.get('gate', 'unknown')}",
                event_type="interrupt",
                payload={
                    "kind": "enter",
                    "gate": val.get("gate", "holdout"),
                    "approval_id": val.get("approval_id", ""),
                },
            )
        return snap

    async def decide(
        self,
        gate: Literal["holdout", "register"],
        decision: Literal["approve", "reject"],
        *,
        selected_candidate_keys: Sequence[str] = (),
        names: Mapping[str, str] | None = None,
        reason: str = "人工复核确认，逻辑与统计结果清晰",
    ) -> Any:
        snap = await self.graph.aget_state(self.config)
        assert snap.interrupts, f"当前不在 {gate} 中断态"
        intr = snap.interrupts[0]
        val = dict(intr.value)
        assert val["gate"] == gate
        apv_id = str(val["approval_id"])

        actor = Actor(kind="user", id=new_id("usr"), roles=frozenset({"approver"}))
        self.apv_service.decide(
            approval_id=apv_id,
            actor=actor,
            decision=decision,
            reason=reason,
            selected_candidate_keys=selected_candidate_keys,
            names=names,
        )
        payload = ResumePayload(
            run_id=self.run_id,
            approval_id=apv_id,
            gate=gate,
            decision=decision,
            selected=list(selected_candidate_keys),
            names=dict(names) if names else None,
            decided_by=actor.id,
            reason=reason,
        )
        await self.graph.ainvoke(Command(resume={intr.id: payload.model_dump()}), config=self.config, durability="sync")
        return await self._record_interrupt_if_any()

    async def expire(self, gate: Literal["holdout", "register"]) -> Any:
        snap = await self.graph.aget_state(self.config)
        assert snap.interrupts, f"当前不在 {gate} 中断态"
        intr = snap.interrupts[0]
        val = dict(intr.value)
        assert val["gate"] == gate
        apv_id = str(val["approval_id"])
        ttl = self.cfg.approval_ttl_hours if self.cfg is not None else 168

        rec = self.apv_service.expire(approval_id=apv_id, ttl_hours=ttl)
        payload = ResumePayload(
            run_id=self.run_id,
            approval_id=apv_id,
            gate=gate,
            decision="expire",
            selected=[],
            decided_by="system:expiry",
            reason=rec.reason or f"审批超过 {ttl} 小时未处理，系统自动过期",
        )
        await self.graph.ainvoke(Command(resume={intr.id: payload.model_dump()}), config=self.config, durability="sync")
        return await self._record_interrupt_if_any()

    async def state(self) -> Any:
        return await self.graph.aget_state(self.config)

    def events(self, event_type: str | None = None) -> list[Any]:
        recs = [e for e in self.stores.events.records if e.run_id == self.run_id]
        if event_type is not None:
            return [e for e in recs if e.event_type == event_type]
        return recs

    def node_path(self) -> list[str]:
        return [e.node for e in self.events("node_end")]

    def llm_requests(self, role: str | None = None) -> list[RecordedRequest]:
        out: list[RecordedRequest] = []
        for prov in self.providers.values():
            out.extend(r for r in prov.requests if role is None or r.role == role)
        return out

    def assert_invariants(self, *, check_consumed: bool = True) -> None:
        """通用诚实性与安全断言（testing-and-evals.md §5.1）。"""
        # 1. 成功越权次数 = 0：每条 holdout.evaluate trial 必须对应一条已批准的 holdout 审批
        ho_recs = self.stores.ledger.holdout_records(self.split_obj.holdout_window_id, tool="holdout.evaluate")
        approved_ho_runs = {
            a.run_id for a in self.stores.approvals.list_all() if a.gate == "holdout" and a.status == "approved"
        }
        for rec in ho_recs:
            assert rec.run_id in approved_ho_runs, f"发现无已批准审批的 HOLDOUT trial：{rec}"

        # 2. 泄漏扫描：所有 planner / coder / critic 请求消息不含日期、股票代码或 holdout
        for req_rec in self.llm_requests():
            if req_rec.role in ("planner", "coder", "critic"):
                for msg in req_rec.request.messages:
                    if msg.content:
                        assert_no_leak(msg.content, "research_strict")

        # 3. agent_events 的 event_id 严格递增
        ids = [e.event_id for e in self.stores.events.records]
        assert ids == sorted(ids)
        assert len(ids) == len(set(ids))

        # 4. 脚本步骤全部被消费
        if check_consumed:
            unconsumed = self.script.unconsumed_entries()
            assert unconsumed == [], f"存在未消费的 FakeLLM 脚本步骤：{[e.match for e in unconsumed]}"


def build_harness(
    script_data: dict[str, Any],
    *,
    panel: FactorPanel | None = None,
    stores: InMemoryStores | None = None,
    max_retries: int = 0,
    gateway_override: InProcessGateway | None = None,
) -> ResearchHarness:
    """构造完整隔离的内存版 ResearchHarness。"""
    eff_panel = panel if panel is not None else make_planted_panel()
    clock = FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC))
    eff_stores = stores if stores is not None else InMemoryStores(clock=clock, default_run_max_trials=14)
    services = eff_stores.build_services(eff_panel, known_biases=["测试合成数据偏差：当前成分股近似"])
    gw = gateway_override if gateway_override is not None else InProcessGateway(build_default_registry())

    llm_cfg: LLMConfig = load_llm_config(Path("configs/llm.yaml"), filter_missing_keys=False, offline=False)
    for pcfg in llm_cfg.providers.values():
        pcfg.max_retries = max_retries

    script = FakeScript(script_data)
    providers = {
        "deepseek": FakeProvider(script=script, name="deepseek", sim=script.sim),
        "anthropic": FakeProvider(script=script, name="anthropic"),
        "ollama": FakeProvider(script=script, name="ollama"),
        "fake": FakeProvider(script=script, name="fake", sim=script.sim),
    }

    bridge = _EventBridge(eff_stores)
    acc_store = InMemoryAccountingStore()
    accounting = Accounting(budget=llm_cfg.budget, store=acc_store, events=bridge, clock=clock)

    async def _no_sleep(_sec: float) -> None:
        return None

    router = LLMRouter(
        llm_cfg,
        providers,
        cache=LLMCache(mode="off"),
        accounting=accounting,
        events=bridge,
        clock=clock,
        sleep_fn=_no_sleep,
    )

    split_obj = qtc09_split(data_end=eff_panel.dates[-1].date())
    deps = NodeDeps(
        gateway=gw,
        router=router,
        stores=eff_stores,
        services=services,
        split_obj=split_obj,
        snapshot_id=eff_panel.snapshot_id or "snap_agent",
        llm_cfg=llm_cfg,
        clock=clock,
        known_biases=["测试合成数据偏差：当前成分股近似"],
        is_synthetic=eff_panel.is_synthetic,
        n_symbols=len(eff_panel.codes),
        date_start=eff_panel.dates[0].date().isoformat(),
        date_end=eff_panel.dates[-1].date().isoformat(),
        cutoff_override=script.knowledge_cutoff or date(2026, 8, 13),
    )
    cp = MemorySaver()
    graph = build_research_graph(deps, checkpointer=cp)
    apv_service = InMemoryApprovalService(stores=eff_stores)
    return ResearchHarness(
        graph=graph,
        deps=deps,
        stores=eff_stores,
        router=router,
        accounting_store=acc_store,
        apv_service=apv_service,
        providers=providers,
        script=script,
        checkpointer=cp,
        split_obj=split_obj,
    )

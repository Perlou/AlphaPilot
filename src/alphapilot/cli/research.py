"""CLI 研究闭环命令：`ap research "<goal>" [--interactive] [--llm ...]`（ROADMAP M3）。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Annotated, Any

import typer
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from alphapilot.agents.common import NodeDeps, render_report
from alphapilot.agents.research import (
    CriticThresholds,
    ResearchCfg,
    ResearchSplit,
    ResumePayload,
    TrialBudget,
    build_fact_store,
    build_research_graph,
    initial_research_state,
)
from alphapilot.core.clock import SystemClock
from alphapilot.core.errors import ConfigError
from alphapilot.core.ids import new_id
from alphapilot.core.manifest import run_manifest
from alphapilot.core.settings import get_settings
from alphapilot.data.lake import Lake
from alphapilot.data.panel import FactorPanel, load_course_panel
from alphapilot.data.snapshot import FileSnapshotRepository
from alphapilot.data.sources.fallback import SyntheticPolicy, policy_from_env
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.llm import (
    Accounting,
    AnthropicProvider,
    DeepSeekProvider,
    FakeProvider,
    FakeScript,
    FileCacheBackend,
    LLMCache,
    LLMConfig,
    LLMRouter,
    OllamaProvider,
    Provider,
    load_llm_config,
)
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.services.approvals import InMemoryApprovalService
from alphapilot.tools import Actor, InMemoryStores, InProcessGateway, build_default_registry


class _EventBridge:
    """将 LLMRouter 的 CoreEventSink 桥接到 InMemoryEventSink（补齐空 run_id）。"""

    def __init__(self, stores: InMemoryStores) -> None:
        self._stores = stores

    def emit(self, *, run_id: str | None, node: str, event_type: str, payload: dict[str, Any]) -> None:
        self._stores.events.emit(run_id=run_id or "", node=node, event_type=event_type, payload=payload)


def _default_fake_script(goal: str) -> FakeScript:
    return FakeScript(
        {
            "meta": {"name": "cli_default_fake", "knowledge_cutoff": "2026-08-13"},
            "planner": [
                {"tool_calls": [{"name": "data_describe", "args": {}}]},
                {
                    "submit": {
                        "hypotheses": [
                            {
                                "statement": f"针对目标「{goal[:40]}」构建低波动溢价因子",
                                "rationale": "高波动股票受散户追捧估值偏高，低波动组合长期更稳健",
                                "family": "volatility",
                                "expected_sign": 1,
                                "fields_hint": ["ret"],
                            },
                            {
                                "statement": "短期大幅回调股票存在流动性反转收益",
                                "rationale": "短期非基本面抛压导致价格超调并随后修复",
                                "family": "reversal",
                                "expected_sign": 1,
                                "fields_hint": ["ret"],
                            },
                        ],
                        "notes": "离线默认脚本假设",
                    }
                },
            ],
            "coder": [
                {"json": {"expr": "-ts_std(ret, 20)", "explanation": "二十日收益率波动率取负"}},
                {"json": {"expr": "-ts_sum(ret, 5)", "explanation": "五日累计收益取负"}},
            ],
            "critic": [
                {
                    "json": {
                        "comments": [
                            {"key": "*", "comment": "逻辑清晰，建议结合留出集表现审慎决策。", "concerns": ["风格暴露"]}
                        ]
                    }
                }
            ],
            "reporter": [
                {
                    "json": {
                        "title": "AlphaPilot 离线研究报告",
                        "sections": [
                            {
                                "id": "summary",
                                "markdown": (
                                    "本次研究共完成 {{run:self.n_trials}} 次试验"
                                    "（项目全局累计 {{ledger:global.n_trials}} 次），"
                                    "当前结论为 `{{run:self.outcome}}`。"
                                ),
                            },
                            {
                                "id": "setup",
                                "markdown": (
                                    "快照 `{{snapshot:self.id}}`（股票数 {{snapshot:self.n_symbols}}），"
                                    "持有期 {{cfg:self.horizon}} 交易日。"
                                ),
                            },
                            {"id": "hypotheses", "markdown": "假设列表已按研究目标生成，见下表。"},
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
                }
            ],
        }
    )


def _load_research_panel(lake_dir: Path | None, *, force_synthetic: bool) -> tuple[FactorPanel, str, list[str]]:
    policy = SyntheticPolicy.FORCE if force_synthetic else policy_from_env(SyntheticPolicy.AUTO)
    if policy is SyntheticPolicy.FORCE:
        panel = synthetic_panel(n=60, seed=42)
        return panel, panel.snapshot_id or new_id("snap"), ["当前运行使用合成数据（synthetic），仅供离线联调。"]

    root = lake_dir if lake_dir is not None else get_settings().lake_dir
    lake = Lake(root, read_only=True)
    if lake.symbols("daily/"):
        repo = FileSnapshotRepository(lake.snapshots_dir)
        manifests = repo.list_manifests()
        latest = manifests[-1] if manifests else None
        panel = load_course_panel(lake, manifest=latest)
        snap_id = (latest.snapshot_id if latest and latest.snapshot_id else panel.snapshot_id) or new_id("snap")
        biases = [b.detail for b in latest.known_biases] if latest is not None else []
        return panel, snap_id, biases

    if policy is SyntheticPolicy.NEVER:
        raise ConfigError(f"数据湖 {root} 为空且 AP_SYNTHETIC_FALLBACK=never；请先运行 `ap data import-qtc`")
    panel = synthetic_panel(n=60, seed=42)
    return panel, panel.snapshot_id or new_id("snap"), ["数据湖为空，已回退至合成数据（synthetic）。"]


def _parse_llm_overrides(llm_opts: list[str]) -> tuple[dict[str, str], bool]:
    overrides: dict[str, str] = {}
    use_fake = False
    for raw in llm_opts:
        item = raw.strip()
        if not item:
            continue
        if item in ("fake", "fake:scripted"):
            overrides["*"] = "fake:scripted"
            use_fake = True
        elif "=" in item:
            role, target = item.split("=", 1)
            t = "fake:scripted" if target.strip() == "fake" else target.strip()
            overrides[role.strip()] = t
            if t.startswith("fake:"):
                use_fake = True
        else:
            overrides["*"] = item
            if item.startswith("fake:"):
                use_fake = True
    return overrides, use_fake


def _build_providers(
    cfg: LLMConfig,
    *,
    goal: str,
    use_fake: bool,
    script_path: Path | None,
    offline: bool,
) -> dict[str, Provider]:
    providers: dict[str, Provider] = {}
    script = FakeScript.from_yaml(script_path) if script_path is not None else _default_fake_script(goal)
    providers["fake"] = FakeProvider(script=script, name="fake")

    if use_fake or offline:
        return providers

    if os.environ.get("DEEPSEEK_API_KEY", "").strip() and "deepseek" in cfg.providers:
        providers["deepseek"] = DeepSeekProvider(cfg.providers["deepseek"])
    if os.environ.get("ANTHROPIC_API_KEY", "").strip() and "anthropic" in cfg.providers:
        providers["anthropic"] = AnthropicProvider(cfg.providers["anthropic"], models=cfg.models)
    if "ollama" in cfg.providers:
        providers["ollama"] = OllamaProvider(cfg.providers["ollama"])
    return providers


def _prompt_interactive_decision(
    *,
    interrupt_val: dict[str, Any],
    run_id: str,
    actor: Actor,
    apv_svc: InMemoryApprovalService,
) -> ResumePayload:
    gate = str(interrupt_val["gate"])
    apv_id = str(interrupt_val["approval_id"])
    candidates = interrupt_val.get("candidates", [])
    approvable = [c for c in candidates if isinstance(c, dict) and c.get("approvable", True)]

    print(f"\n================ 人工审批：{gate} ({apv_id}) ================")
    contam = interrupt_val.get("contamination", {})
    if isinstance(contam, dict) and contam.get("notice"):
        print(f"污染提示：{contam['notice']}")
    for idx, c in enumerate(candidates, start=1):
        if not isinstance(c, dict):
            continue
        key = c.get("candidate_key", "")
        expr = c.get("expr", "")
        ok_tag = "可审批" if c.get("approvable", True) else f"禁止批准({','.join(c.get('hard_fail', []))})"
        print(f"  [{idx}] {key} | {expr} | {ok_tag}")

    raw_act = (
        typer.prompt("请输入审批决定（approve / reject）", default="approve" if approvable else "reject")
        .strip()
        .lower()
    )
    decision: Any = "approve" if raw_act in ("approve", "a", "y", "yes") and approvable else "reject"
    selected: list[str] = []
    if decision == "approve":
        default_keys = ",".join(str(c["candidate_key"]) for c in approvable[:2])
        raw_sel = typer.prompt("请输入要批准的候选 key（逗号分隔）", default=default_keys).strip()
        selected = [k.strip() for k in raw_sel.split(",") if k.strip()]

    reason = typer.prompt("请输入审批理由（必填）", default="终端人工复核确认").strip() or "终端人工复核确认"

    apv_svc.decide(
        approval_id=apv_id,
        actor=actor,
        decision=decision,
        reason=reason,
        selected_candidate_keys=selected,
        channel="cli_local",
    )
    return ResumePayload(
        run_id=run_id,
        approval_id=apv_id,
        gate="holdout" if gate == "holdout" else "register",
        decision=decision,
        selected=selected,
        decided_by=actor.id,
        reason=reason,
    )


async def _run_research_async(  # noqa: PLR0915
    *,
    goal: str,
    interactive: bool,
    llm_opts: list[str],
    script_path: Path | None,
    max_trials: int | None,
    lake_dir: Path | None,
    force_synthetic: bool,
    out_dir: Path,
) -> dict[str, Any]:
    settings = get_settings()
    offline = settings.offline or os.environ.get("AP_OFFLINE") == "1"
    overrides, use_fake = _parse_llm_overrides(llm_opts)
    if offline and not overrides:
        overrides["*"] = "fake:scripted"
        use_fake = True

    llm_cfg = load_llm_config(
        settings.config_dir / "llm.yaml",
        offline=offline,
        filter_missing_keys=not use_fake,
    )
    providers = _build_providers(llm_cfg, goal=goal, use_fake=use_fake, script_path=script_path, offline=offline)

    panel, snap_id, biases = _load_research_panel(lake_dir, force_synthetic=force_synthetic)
    split_obj = qtc09_split(data_end=panel.dates[-1].date())
    res_yaml = settings.research.get("research", {}) if isinstance(settings.research, dict) else {}
    critic_yaml = settings.research.get("critic", {}) if isinstance(settings.research, dict) else {}

    eff_max_trials = max_trials if max_trials is not None else int(res_yaml.get("max_trials", 14))
    cfg = ResearchCfg(
        snapshot_id=snap_id,
        splits=ResearchSplit(
            split_id=split_obj.split_id,
            is_start=split_obj.is_start.isoformat(),
            is_end=split_obj.is_end.isoformat(),
            embargo_days=split_obj.embargo_days,
            holdout_start=split_obj.holdout_start.isoformat(),
            holdout_end=split_obj.holdout_end.isoformat(),
            holdout_window_id=split_obj.holdout_window_id,
            data_end=split_obj.data_end.isoformat(),
        ),
        horizon=int(res_yaml.get("horizon", 5)),
        sample_every=int(res_yaml.get("sample_every", 5)),
        k_hypotheses=int(res_yaml.get("k_hypotheses", 3)),
        budget=TrialBudget(
            max_trials=eff_max_trials,
            max_llm_usd=llm_cfg.budget.run_usd,
            report_reserve_usd=llm_cfg.budget.report_reserve_usd,
        ),
        holdout_limit=int(res_yaml.get("holdout_limit", 2)),
        target_candidates=int(res_yaml.get("target_candidates", 2)),
        max_variants_per_hypothesis=int(res_yaml.get("max_variants_per_hypothesis", 2)),
        max_plan_rounds=int(res_yaml.get("max_plan_rounds", 2)),
        max_repairs=int(res_yaml.get("max_repairs", 2)),
        holdout_corr_threshold=float(res_yaml.get("holdout_corr_threshold", 0.95)),
        approval_ttl_hours=int(res_yaml.get("approval_ttl_hours", 168)),
        critic=CriticThresholds.model_validate(critic_yaml) if critic_yaml else CriticThresholds(),
        llm_overrides=overrides,
    )

    clock = SystemClock()
    stores = InMemoryStores(clock=clock, default_run_max_trials=eff_max_trials)
    services = stores.build_services(panel, known_biases=biases)
    gw = InProcessGateway(build_default_registry())

    cache_mode: Any = "off" if use_fake else llm_cfg.cache.mode
    cache = LLMCache(mode=cache_mode, backend=FileCacheBackend(Path(llm_cfg.cache.file_dir)))
    bridge = _EventBridge(stores)
    accounting = Accounting(budget=llm_cfg.budget, events=bridge, clock=clock)
    router = LLMRouter(llm_cfg, providers, cache=cache, accounting=accounting, events=bridge, clock=clock)

    deps = NodeDeps(
        gateway=gw,
        router=router,
        stores=stores,
        services=services,
        split_obj=split_obj,
        snapshot_id=snap_id,
        llm_cfg=llm_cfg,
        clock=clock,
        known_biases=biases,
        is_synthetic=panel.is_synthetic,
        n_symbols=len(panel.codes),
        date_start=panel.dates[0].date().isoformat(),
        date_end=panel.dates[-1].date().isoformat(),
    )
    graph = build_research_graph(deps, checkpointer=MemorySaver())
    apv_svc = InMemoryApprovalService(stores=stores)
    local_actor = Actor(kind="user", id=new_id("usr"), roles=frozenset({"admin", "approver"}))

    run_id = new_id("run")
    stores.ledger.configure_run(run_id, max_trials=eff_max_trials)
    config: dict[str, Any] = {"configurable": {"thread_id": run_id}}
    init_state = initial_research_state(run_id=run_id, goal=goal, cfg=cfg)

    await graph.ainvoke(init_state, config=config)

    while True:
        snap = await graph.aget_state(config)
        if not snap.interrupts:
            break
        intr = snap.interrupts[0]
        intr_val = dict(intr.value) if isinstance(intr.value, dict) else {}
        stores.events.emit(
            run_id=run_id,
            node=f"gate_{intr_val.get('gate', 'unknown')}",
            event_type="interrupt",
            payload={
                "kind": "enter",
                "gate": intr_val.get("gate", "holdout"),
                "approval_id": intr_val.get("approval_id", ""),
            },
        )
        if not interactive:
            break
        resume_payload = _prompt_interactive_decision(
            interrupt_val=intr_val,
            run_id=run_id,
            actor=local_actor,
            apv_svc=apv_svc,
        )
        await graph.ainvoke(Command(resume={intr.id: resume_payload.model_dump()}), config=config)

    final_snap = await graph.aget_state(config)
    final_vals: dict[str, Any] = dict(final_snap.values)
    run_out_dir = out_dir / run_id
    run_out_dir.mkdir(parents=True, exist_ok=True)

    report_path: Path | None = None
    if final_vals.get("report_template"):
        facts = build_fact_store(final_vals, deps)  # type: ignore[arg-type]
        plain_md = render_report(str(final_vals["report_template"]), facts, plain=True).md
        report_path = run_out_dir / "report.md"
        report_path.write_text(plain_md, encoding="utf-8")

    manifest_data = run_manifest(
        cfg.model_dump(),
        extra={
            "run_id": run_id,
            "status": str(final_vals.get("status", "")),
            "outcome": str(final_vals.get("outcome", "")),
            "n_trials": len(set(final_vals.get("trial_ids", []))),
            "llm_cost_usd": accounting.run_spent(run_id),
        },
    )
    manifest_path = run_out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "run_id": run_id,
        "status": "awaiting_approval" if final_snap.interrupts else str(final_vals.get("status", "")),
        "outcome": str(final_vals.get("outcome", "") or ""),
        "n_trials": len(set(final_vals.get("trial_ids", []))),
        "llm_cost_usd": accounting.run_spent(run_id),
        "report_path": str(report_path) if report_path else None,
        "manifest_path": str(manifest_path),
    }


def cmd_research(
    ctx: typer.Context,
    goal: Annotated[str, typer.Argument(help="量化研究目标描述。")],
    *,
    interactive: Annotated[
        bool, typer.Option("--interactive", help="在终端进行人工审批（holdout 与 register）。")
    ] = False,
    llm: Annotated[
        list[str] | None, typer.Option("--llm", help="覆盖模型（如 fake 或 planner=deepseek:deepseek-v4-pro）。")
    ] = None,
    script: Annotated[Path | None, typer.Option("--script", help="FakeLLM YAML 脚本路径。")] = None,
    max_trials: Annotated[int | None, typer.Option("--max-trials", help="单次研究最大 IS 试验数。")] = None,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="AlphaPilot 数据湖根目录。")] = None,
    synthetic: Annotated[bool, typer.Option("--synthetic", help="强制使用合成面板运行。")] = False,
    out_dir: Annotated[Path, typer.Option("--out", help="报告与 manifest 输出目录。")] = Path("outputs"),
) -> None:
    """运行端到端 Research Graph 研究流程并将报告写入 outputs/。"""
    result = asyncio.run(
        _run_research_async(
            goal=goal,
            interactive=interactive,
            llm_opts=list(llm or []),
            script_path=script,
            max_trials=max_trials,
            lake_dir=lake_dir,
            force_synthetic=synthetic,
            out_dir=out_dir,
        )
    )
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Run ID   : {result['run_id']}")
        print(f"Status   : {result['status']}")
        print(f"Outcome  : {result['outcome'] or '-'}")
        print(f"Trials   : {result['n_trials']}")
        print(f"LLM Cost : ${result['llm_cost_usd']:.4f}")
        if result["report_path"]:
            print(f"Report   : {result['report_path']}")
        print(f"Manifest : {result['manifest_path']}")

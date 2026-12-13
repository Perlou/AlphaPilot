"""report 节点：LLM 撰写占位符报告草稿 + 代码渲染（失败时确定性兜底，agents.md §1.3 & §6）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.context import PROMPT_VERSIONS, ContextBuilder
from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.common.faithfulness import (
    NEGATIVE_OUTCOMES,
    PLACEHOLDER_RE,
    render_fallback_report,
    render_report,
)
from alphapilot.agents.research.facts import build_fact_store
from alphapilot.agents.research.state import ResearchState, RunStatus
from alphapilot.llm.errors import LLMBudgetExceeded, LLMUnavailable
from alphapilot.llm.schemas import ReportDraft
from alphapilot.llm.types import CallCtx

_SECTION_TITLES: dict[str, str] = {
    "summary": "摘要",
    "setup": "研究目标与设置",
    "hypotheses": "假设清单",
    "trials": "试验与多重检验",
    "candidates": "候选因子",
    "holdout": "留出集检验",
    "backtest": "回测（成本后）",
    "failed": "未通过的假设及原因",
    "evidence": "证据等级与污染警告",
    "biases": "已知偏差",
    "appendix": "附录",
}

_AUTO_BLOCKS: dict[str, str] = {
    "failed": "{{table:failed_hypotheses}}",
    "evidence": "{{block:evidence}}",
    "biases": "{{block:known_biases}}",
}


def _assemble_template(draft: ReportDraft, *, outcome: str) -> str:
    parts = [f"# {draft.title}", ""]
    for sec in draft.sections:
        body = sec.markdown.strip()
        if (
            sec.id == "summary"
            and outcome in NEGATIVE_OUTCOMES
            and "{{block:negative_statement}}" not in body
            and "本次研究未发现通过多重检验的因子。" not in body
        ):
            body = f"{{{{block:negative_statement}}}}\n\n{body}"
        if sec.id in _AUTO_BLOCKS and _AUTO_BLOCKS[sec.id] not in body:
            body = f"{_AUTO_BLOCKS[sec.id]}\n\n{body}" if body else _AUTO_BLOCKS[sec.id]
        parts.append(f"<!-- section:{sec.id} -->")
        parts.append(f"## {_SECTION_TITLES.get(sec.id, sec.id)}")
        parts.append("")
        parts.append(body)
        parts.append("")
    return "\n".join(parts)


def make_report_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def report_node(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "report")
        deps.emit(
            run_id=run_id, node="report", event_type="node_start", payload={"attempt": attempt, "resumed": resumed}
        )
        t0 = time.perf_counter()

        facts = build_fact_store(state, deps)
        report_facts_payload = {
            "run": facts.run,
            "ledger": facts.ledger,
            "snapshot": facts.snapshot,
            "hypotheses": facts.hypotheses,
            "trials": list(facts.trials.values()),
            "candidates": list(facts.candidates.values()),
            "holdouts": list(facts.holdouts.values()),
            "backtests": list(facts.backtests.values()),
            "known_biases": facts.known_biases,
            "holdout_declined_reason": facts.holdout_declined_reason,
            "holdout_skipped": facts.holdout_skipped,
        }

        step_idx = state["llm_steps"].get("reporter", 0)
        new_steps = dict(state["llm_steps"])
        new_steps["reporter"] = step_idx + 1
        fallback = False

        try:
            msgs = ContextBuilder.build_reporter(
                report_facts=report_facts_payload,
                faithfulness_issues=list(state["faithfulness_issues"]) if state["faithfulness_issues"] else None,
            )
            draft, _meta = await deps.router.complete_structured(
                "reporter",
                msgs,
                ReportDraft,
                ctx=CallCtx(
                    run_id=run_id,
                    node="report",
                    role="reporter",
                    step=step_idx,
                    prompt_version=PROMPT_VERSIONS["reporter"],
                    reserve_pool="report",
                    llm_overrides=dict(cfg.llm_overrides),
                ),
            )
            template = _assemble_template(draft, outcome=str(state["outcome"] or ""))
            n_sections = len(draft.sections)
        except (LLMUnavailable, LLMBudgetExceeded):
            template = render_fallback_report(facts)
            n_sections = len(_SECTION_TITLES)
            fallback = True

        rendered = render_report(template, facts)
        n_placeholders = len(PLACEHOLDER_RE.findall(template))
        dur = int((time.perf_counter() - t0) * 1000)

        deps.emit(
            run_id=run_id,
            node="report",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["report_template", "report_md", "status"],
                "sections": n_sections,
                "n_placeholders": n_placeholders,
                "fallback": fallback,
            },
        )
        return {
            "report_template": template,
            "report_md": rendered.md,
            "status": RunStatus.running,
            "llm_steps": new_steps,
            "llm_cost_usd": deps.router.accounting.run_spent(run_id),
        }

    return report_node

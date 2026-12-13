"""faithfulness 节点：检查占位符、数字池、必需章节与阴性声明句，失败重写 1 次否则兜底。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.common.faithfulness import (
    check_faithfulness,
    render_fallback_report,
    render_report,
)
from alphapilot.agents.research.facts import build_fact_store, registerable_candidates
from alphapilot.agents.research.state import ResearchState, RunOutcome, RunStatus


def make_faithfulness_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def faithfulness_node(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "faithfulness")
        deps.emit(
            run_id=run_id,
            node="faithfulness",
            event_type="node_start",
            payload={"attempt": attempt, "resumed": resumed},
        )
        t0 = time.perf_counter()

        facts = build_fact_store(state, deps)
        template = state["report_template"] or ""
        issues = check_faithfulness(template, facts)
        block_issues = [i for i in issues if i.severity == "block"]

        for iss in issues:
            deps.emit(
                run_id=run_id,
                node="faithfulness",
                event_type="guardrail",
                payload={
                    "code": iss.code,
                    "message": iss.format_str(),
                    "severity": "warn",
                },
            )

        rewrites = state["report_rewrites"]
        fallback = False
        final_template = template
        final_md = state["report_md"]
        formatted_blocks = [i.format_str() for i in block_issues]

        # 1. 有 block 问题且还能重写（report_rewrites < 1）-> 回 report 重写
        if block_issues and rewrites < 1:
            dur = int((time.perf_counter() - t0) * 1000)
            deps.emit(
                run_id=run_id,
                node="faithfulness",
                event_type="node_end",
                payload={
                    "duration_ms": dur,
                    "updates": ["faithfulness_issues", "report_rewrites", "faithfulness_next"],
                    "issues": len(block_issues),
                    "fallback": False,
                    "kind": "route",
                    "route": "report",
                },
            )
            return {
                "faithfulness_issues": formatted_blocks,
                "report_rewrites": rewrites + 1,
                "faithfulness_next": "report",
            }

        # 2. 第二次仍不通过 -> 切换确定性兜底报告并复查（必然通过）
        if block_issues:
            fallback = True
            final_template = render_fallback_report(facts)
            final_md = render_report(final_template, facts).md
            formatted_blocks = []

        # 3. 通过检查：决定进入 gate_register 还是 END
        reg_cands = registerable_candidates(state)
        if reg_cands:
            next_route = "gate_register"
            new_status = RunStatus.running
            new_outcome = state["outcome"]
        else:
            next_route = "end"
            new_status = RunStatus.completed
            new_outcome = state["outcome"]
            # 若经过了 holdout 审批（approved）但最终无可登记候选（全部 reversed 或全部被护栏跳过），记为 holdout_failed
            ho_apv_id = state["approvals"].get("holdout")
            ho_apv = deps.stores.approvals.get(ho_apv_id) if ho_apv_id else None
            if new_outcome is None and ho_apv is not None and ho_apv.status == "approved":
                new_outcome = RunOutcome.holdout_failed

        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="faithfulness",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["faithfulness_issues", "report_md", "status", "outcome", "faithfulness_next"],
                "issues": len(formatted_blocks),
                "fallback": fallback,
                "kind": "route",
                "route": next_route,
            },
        )
        return {
            "faithfulness_issues": formatted_blocks,
            "report_template": final_template,
            "report_md": final_md,
            "status": new_status,
            "outcome": new_outcome,
            "faithfulness_next": next_route,
        }

    return faithfulness_node

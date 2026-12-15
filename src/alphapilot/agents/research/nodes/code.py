"""code 节点：将当前假设翻译为单个因子 DSL 表达式（agents.md §1.3 & §2.3）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.context import PROMPT_VERSIONS, ContextBuilder
from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.state import DraftExpr, ResearchState
from alphapilot.llm.errors import LLMBudgetExceeded, LLMUnavailable
from alphapilot.llm.schemas import DraftOut
from alphapilot.llm.types import CallCtx


def make_code_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def code(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "code")
        deps.emit(run_id=run_id, node="code", event_type="node_start", payload={"attempt": attempt, "resumed": resumed})
        t0 = time.perf_counter()

        hyp = state["hypotheses"][state["cursor"]]
        cur_draft = state["draft"]
        is_revise = state["route"] == "revise"

        variant = cur_draft.variant if (cur_draft is not None and cur_draft.hid == hyp.hid) else 0
        repair_count = cur_draft.repair_count if (cur_draft is not None and cur_draft.hid == hyp.hid) else 0
        last_error = (
            cur_draft.last_error if (cur_draft is not None and cur_draft.hid == hyp.hid and not is_revise) else None
        )
        revise_feedback = (
            cur_draft.last_error if (cur_draft is not None and cur_draft.hid == hyp.hid and is_revise) else None
        )

        messages = ContextBuilder.build_coder(
            statement=hyp.statement,
            rationale=hyp.rationale,
            family=hyp.family,
            expected_sign=hyp.expected_sign,
            last_error=last_error,
            revise_feedback=revise_feedback,
            alt_fields=deps.alt_fields_available,
        )

        step_idx = state["llm_steps"].get("coder", 0)
        new_steps = dict(state["llm_steps"])
        new_steps["coder"] = step_idx + 1

        try:
            draft_out, _meta = await deps.router.complete_structured(
                "coder",
                messages,
                DraftOut,
                ctx=CallCtx(
                    run_id=run_id,
                    node="code",
                    role="coder",
                    step=step_idx,
                    prompt_version=PROMPT_VERSIONS["coder"],
                    llm_overrides=dict(cfg.llm_overrides),
                    hid=hyp.hid,
                ),
            )
            new_draft = DraftExpr(
                hid=hyp.hid,
                variant=variant,
                expr=draft_out.expr.strip(),
                explanation=draft_out.explanation,
                repair_count=repair_count,
                last_error=None,
            )
            code_next = "validate"
        except LLMBudgetExceeded as exc:
            dur = int((time.perf_counter() - t0) * 1000)
            deps.emit(
                run_id=run_id,
                node="code",
                event_type="node_end",
                payload={"duration_ms": dur, "updates": ["errors", "route"], "kind": "route", "route": "critic"},
            )
            return {
                "route": None,
                "errors": [f"budget:{exc.code}"],
                "code_next": "critic",
                "llm_steps": new_steps,
                "llm_cost_usd": deps.router.accounting.run_spent(run_id),
            }
        except LLMUnavailable:
            new_draft = DraftExpr(
                hid=hyp.hid,
                variant=variant,
                expr="",
                explanation="",
                repair_count=repair_count,
                last_error="llm_unavailable",
            )
            code_next = "validate"

        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="code",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["draft", "route"],
                "hid": hyp.hid,
                "variant": variant,
                "repair_count": repair_count,
            },
        )
        return {
            "draft": new_draft,
            "route": None,
            "code_next": code_next,
            "llm_steps": new_steps,
            "llm_cost_usd": deps.router.accounting.run_spent(run_id),
        }

    return code

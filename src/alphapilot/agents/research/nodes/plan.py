"""plan 节点：有限 ReAct 探索工具并生成本轮可证伪因子假设（agents.md §1.3 & §2.2）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.context import PROMPT_VERSIONS, ContextBuilder, sanitize_goal
from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.state import Hypothesis, ResearchState, RunOutcome, RunStatus
from alphapilot.llm.errors import LLMBudgetExceeded, LLMUnavailable
from alphapilot.llm.schemas import PlanOutput
from alphapilot.llm.types import CallCtx, LLMToolSpec

_PLANNER_TOOLS: tuple[str, ...] = ("data.describe", "research.trials", "registry.list")
_PLANNER_ALT_TOOLS: tuple[str, ...] = ("alt.sentiment_summary", "rag.search_reports")


def _norm_stmt(text: str) -> str:
    return " ".join(text.strip().lower().split())


def make_plan_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:  # noqa: PLR0915
    async def plan(state: ResearchState) -> dict[str, Any]:  # noqa: PLR0912, PLR0915
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "plan")
        deps.emit(run_id=run_id, node="plan", event_type="node_start", payload={"attempt": attempt, "resumed": resumed})
        t0 = time.perf_counter()

        clean_goal, n_goal_red = sanitize_goal(state["goal"])
        if n_goal_red > 0:
            deps.emit(
                run_id=run_id,
                node="plan",
                event_type="guardrail",
                payload={
                    "code": "W_GOAL_SANITIZED",
                    "message": f"研究目标包含 {n_goal_red} 处日期或股票代码，已脱敏",
                    "severity": "warn",
                },
            )

        prior_summary: list[dict[str, Any]] | None = None
        if state["hypotheses"]:
            prior_summary = [
                {"hid": h.hid, "family": h.family, "status": h.status, "fail_reasons": list(h.fail_reasons)}
                for h in state["hypotheses"]
            ]

        has_alt_fields = bool(deps.alt_fields_available)
        has_rag = deps.services.alt_rag_store is not None

        messages = ContextBuilder.build_planner(
            goal=clean_goal,
            k_hypotheses=cfg.k_hypotheses,
            horizon=cfg.horizon,
            sample_every=cfg.sample_every,
            prior_summary=prior_summary,
            alt_fields=deps.alt_fields_available,
            rag_available=has_rag,
        )

        # 基础只读工具 + 按需暴露 M8 另类情绪摘要与 PIT 研报检索工具（严格受 G1/G5/G6 约束）
        planner_tool_names: list[str] = list(_PLANNER_TOOLS)
        if has_alt_fields:
            planner_tool_names.append("alt.sentiment_summary")
        if has_rag:
            planner_tool_names.append("rag.search_reports")

        llm_tools: list[LLMToolSpec] = []
        for tname in planner_tool_names:
            spec = deps.gateway.registry.resolve(tname)
            llm_tools.append(
                LLMToolSpec(
                    wire_name=spec.wire_name,
                    description=spec.description,
                    input_schema=spec.input_model.model_json_schema(),
                )
            )

        def _exec_tool(tool_name: str, args: dict[str, Any]) -> Any:
            tctx = deps.tool_ctx(
                run_id=run_id,
                node="plan",
                profile="research",
                horizon=cfg.horizon,
                sample_every=cfg.sample_every,
                holdout_limit=cfg.holdout_limit,
                holdout_corr_threshold=cfg.holdout_corr_threshold,
            )
            return deps.gateway.call(tool_name, args, tctx)

        step_start = state["llm_steps"].get("planner", 0)
        rcfg = deps.llm_cfg.roles.get("planner")
        max_steps = rcfg.tool_loop.max_steps if (rcfg and rcfg.tool_loop) else 6

        cur_round = state["plan_round"]
        existing_hyps = list(state["hypotheses"])
        new_steps = dict(state["llm_steps"])

        try:
            loop_res = await deps.router.run_tool_loop(
                "planner",
                messages,
                llm_tools,
                max_steps,
                executor=_exec_tool,
                final_schema=PlanOutput,
                ctx=CallCtx(
                    run_id=run_id,
                    node="plan",
                    role="planner",
                    step=step_start,
                    prompt_version=PROMPT_VERSIONS["planner"],
                    llm_overrides=dict(cfg.llm_overrides),
                ),
            )
            new_steps["planner"] = step_start + len(loop_res.metas)
            tool_calls_used = loop_res.tool_calls_used
            draft_hyps = loop_res.final.hypotheses
        except LLMBudgetExceeded as exc:
            dur = int((time.perf_counter() - t0) * 1000)
            deps.emit(
                run_id=run_id,
                node="plan",
                event_type="node_end",
                payload={"duration_ms": dur, "updates": ["errors", "plan_next"], "n_hypotheses": 0},
            )
            if cur_round == 0 and not existing_hyps:
                return {
                    "plan_round": cur_round + 1,
                    "status": RunStatus.running,
                    "outcome": RunOutcome.negative_budget,
                    "errors": [f"budget:{exc.code}"],
                    "plan_next": "report",
                    "llm_cost_usd": deps.router.accounting.run_spent(run_id),
                }
            return {
                "plan_round": cur_round + 1,
                "errors": [f"budget:{exc.code}"],
                "plan_next": "critic",
                "llm_cost_usd": deps.router.accounting.run_spent(run_id),
            }
        except LLMUnavailable as exc:
            dur = int((time.perf_counter() - t0) * 1000)
            deps.emit(
                run_id=run_id,
                node="plan",
                event_type="node_end",
                payload={"duration_ms": dur, "updates": ["errors", "plan_next"], "n_hypotheses": 0},
            )
            if cur_round == 0 and not existing_hyps:
                return {
                    "plan_round": cur_round + 1,
                    "status": RunStatus.running,
                    "outcome": RunOutcome.llm_unavailable,
                    "errors": [f"llm_unavailable:{exc}"],
                    "plan_next": "report",
                    "llm_cost_usd": deps.router.accounting.run_spent(run_id),
                }
            return {
                "plan_round": cur_round + 1,
                "errors": [f"llm_unavailable:{exc}"],
                "plan_next": "critic",
                "llm_cost_usd": deps.router.accounting.run_spent(run_id),
            }

        # 对新假设按归一化 statement 去重
        seen = {_norm_stmt(h.statement) for h in existing_hyps}
        added: list[Hypothesis] = []
        next_hid = (max((h.hid for h in existing_hyps), default=0)) + 1
        for hd in draft_hyps:
            norm = _norm_stmt(hd.statement)
            if norm in seen:
                continue
            seen.add(norm)
            added.append(
                Hypothesis(
                    hid=next_hid,
                    statement=hd.statement,
                    rationale=hd.rationale,
                    family=hd.family,
                    expected_sign=hd.expected_sign,
                    plan_round=cur_round,
                )
            )
            next_hid += 1

        combined = [*existing_hyps, *added]
        dur = int((time.perf_counter() - t0) * 1000)
        if added:
            new_cursor = len(existing_hyps)
            plan_next = "code"
        elif cur_round == 0 and not existing_hyps:
            new_cursor = 0
            plan_next = "report"
        else:
            new_cursor = max(0, len(existing_hyps) - 1)
            plan_next = "critic"

        deps.emit(
            run_id=run_id,
            node="plan",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["hypotheses", "cursor", "plan_round", "draft"],
                "n_hypotheses": len(added),
                "tool_calls_used": tool_calls_used,
                "kind": "route",
                "route": plan_next,
            },
        )
        out: dict[str, Any] = {
            "hypotheses": combined,
            "cursor": new_cursor,
            "plan_round": cur_round + 1,
            "draft": None,
            "status": RunStatus.running,
            "plan_next": plan_next,
            "llm_steps": new_steps,
            "llm_cost_usd": deps.router.accounting.run_spent(run_id),
        }
        if plan_next == "report":
            out["outcome"] = RunOutcome.negative_exhausted
        return out

    return plan

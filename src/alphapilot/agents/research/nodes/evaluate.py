"""evaluate 节点：通过 ToolGateway 调用 factor.evaluate 计入全局 trial 账本（agents.md §1.3）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.state import ResearchState
from alphapilot.tools.errors import BudgetExceeded


def make_evaluate_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def evaluate_node(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "evaluate")
        deps.emit(
            run_id=run_id, node="evaluate", event_type="node_start", payload={"attempt": attempt, "resumed": resumed}
        )
        t0 = time.perf_counter()

        draft = state["draft"]
        assert draft is not None  # noqa: S101
        assert draft.canonical_hash is not None  # noqa: S101
        hyps = [h.model_copy(deep=True) for h in state["hypotheses"]]
        cur_hyp = hyps[state["cursor"]]

        idem_key = f"run:{run_id}:eval:{draft.canonical_hash}:{cfg.splits.split_id}:{cfg.horizon}:{cfg.sample_every}"
        tctx = deps.tool_ctx(
            run_id=run_id,
            node="evaluate",
            profile="research",
            horizon=cfg.horizon,
            sample_every=cfg.sample_every,
            holdout_limit=cfg.holdout_limit,
            holdout_corr_threshold=cfg.holdout_corr_threshold,
            idempotency_key=idem_key,
        )

        try:
            res = deps.gateway.call_or_raise(
                "factor.evaluate",
                {"expr": draft.expr, "hypothesis_ref": f"{run_id}:{cur_hyp.hid}"},
                tctx,
            )
        except BudgetExceeded as exc:
            used, _ = deps.stores.ledger.run_usage(run_id)
            dur = int((time.perf_counter() - t0) * 1000)
            deps.emit(
                run_id=run_id,
                node="evaluate",
                event_type="node_end",
                payload={"duration_ms": dur, "updates": ["budget_used", "errors"], "budget_exceeded": exc.code},
            )
            return {
                "budget_used": used,
                "errors": [f"budget:{exc.code}"],
            }

        assert res.data is not None  # noqa: S101
        tid = int(res.data["trial_id"])
        if tid not in cur_hyp.trial_ids:
            cur_hyp.trial_ids.append(tid)
        cur_hyp.n_variants = max(cur_hyp.n_variants, draft.variant + 1)
        cur_hyp.status = "testing"

        used, _ = deps.stores.ledger.run_usage(run_id)
        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="evaluate",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["trial_ids", "budget_used", "hypotheses"],
                "trial_id": tid,
                "reused": bool(res.data.get("reused", False)),
            },
        )
        return {
            "trial_ids": [tid],
            "budget_used": used,
            "hypotheses": hyps,
        }

    return evaluate_node

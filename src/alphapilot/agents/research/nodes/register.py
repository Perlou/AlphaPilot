"""register 节点：调用内部工具 registry.register 将已批准候选因子登记为 approved（agents.md §1.3）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.state import ResearchState, RunOutcome, RunStatus


def make_register_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def register_node(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "register")
        deps.emit(
            run_id=run_id, node="register", event_type="node_start", payload={"attempt": attempt, "resumed": resumed}
        )
        t0 = time.perf_counter()

        apv_id = state["approvals"]["register"]
        tctx = deps.tool_ctx(
            run_id=run_id,
            node="register",
            profile="internal",
            horizon=cfg.horizon,
            sample_every=cfg.sample_every,
        )
        res = deps.gateway.call_or_raise("registry.register", {"approval_id": apv_id}, tctx)
        factors = res.data.get("factors", []) if res.data is not None else []

        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="register",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["status", "outcome"],
                "n_registered": len(factors),
            },
        )
        return {
            "status": RunStatus.completed,
            "outcome": RunOutcome.registered,
        }

    return register_node

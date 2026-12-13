"""backtest 节点：对完成 holdout 的候选依次运行 IS 与 HOLDOUT 成本后回测（agents.md §1.3）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.state import ResearchState


def make_backtest_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def backtest_node(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "backtest")
        deps.emit(
            run_id=run_id, node="backtest", event_type="node_start", payload={"attempt": attempt, "resumed": resumed}
        )
        t0 = time.perf_counter()

        apv_id = state["approvals"].get("holdout")
        bt_ids: list[str] = []
        new_errors: list[str] = []

        for hr in state["holdout_results"]:
            # 1. IS 回测（internal profile 使用 post_gate 额度，不被 explore 预算阻断）
            idem_is = f"run:{run_id}:bt:{hr.canonical_hash}:IS:topn:30:5"
            tctx_is = deps.tool_ctx(
                run_id=run_id,
                node="backtest",
                profile="internal",
                horizon=cfg.horizon,
                sample_every=cfg.sample_every,
                idempotency_key=idem_is,
            )
            res_is = deps.gateway.call(
                "backtest.run",
                {"trial_id": hr.is_trial_id, "window": "IS", "method": "topn", "top_n": 30, "n_quantiles": 5},
                tctx_is,
            )
            if res_is.ok and res_is.data is not None:
                bt_ids.append(str(res_is.data["backtest_id"]))
            else:
                code = res_is.error.code if res_is.error else "E_INTERNAL"
                new_errors.append(f"backtest:IS:{hr.key}:{code}")

            # 2. HOLDOUT 回测（必须带 approval_id 且同窗口已有 holdout.evaluate trial）
            if apv_id:
                idem_ho = f"run:{run_id}:bt:{hr.canonical_hash}:HOLDOUT:topn:30:5"
                tctx_ho = deps.tool_ctx(
                    run_id=run_id,
                    node="backtest",
                    profile="internal",
                    horizon=cfg.horizon,
                    sample_every=cfg.sample_every,
                    idempotency_key=idem_ho,
                )
                res_ho = deps.gateway.call(
                    "backtest.run",
                    {
                        "trial_id": hr.is_trial_id,
                        "window": "HOLDOUT",
                        "approval_id": apv_id,
                        "method": "topn",
                        "top_n": 30,
                        "n_quantiles": 5,
                    },
                    tctx_ho,
                )
                if res_ho.ok and res_ho.data is not None:
                    bt_ids.append(str(res_ho.data["backtest_id"]))
                else:
                    code = res_ho.error.code if res_ho.error else "E_INTERNAL"
                    new_errors.append(f"backtest:HOLDOUT:{hr.key}:{code}")

        used, _ = deps.stores.ledger.run_usage(run_id)
        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="backtest",
            event_type="node_end",
            payload={"duration_ms": dur, "updates": ["backtest_ids", "budget_used"], "n_backtests": len(bt_ids)},
        )
        out: dict[str, Any] = {"backtest_ids": bt_ids, "budget_used": used}
        if new_errors:
            out["errors"] = new_errors
        return out

    return backtest_node

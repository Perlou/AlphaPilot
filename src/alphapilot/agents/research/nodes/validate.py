"""validate 节点：确定性 DSL AST 白名单校验与 IS 哈希去重（不计 trial，agents.md §1.3）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.state import ResearchState


def make_validate_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def validate_node(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "validate")
        deps.emit(
            run_id=run_id, node="validate", event_type="node_start", payload={"attempt": attempt, "resumed": resumed}
        )
        t0 = time.perf_counter()

        draft = state["draft"]
        assert draft is not None  # noqa: S101

        if not draft.expr.strip():
            valid = False
            err_msg: str | None = draft.last_error or "DSL 表达式为空"
            chash: str | None = None
            dup_tid: int | None = None
        else:
            tctx = deps.tool_ctx(
                run_id=run_id,
                node="validate",
                profile="research",
                horizon=cfg.horizon,
                sample_every=cfg.sample_every,
            )
            res = deps.gateway.call("factor.validate", {"expr": draft.expr}, tctx)
            if not res.ok or res.data is None:
                valid = False
                err_msg = res.error.message if res.error is not None else "DSL 校验失败"
                chash = None
                dup_tid = None
            else:
                valid = bool(res.data.get("valid", False))
                err_msg = res.data.get("error")
                chash = res.data.get("canonical_hash")
                dup_obj = res.data.get("duplicate_of")
                dup_tid = int(dup_obj["trial_id"]) if isinstance(dup_obj, dict) and "trial_id" in dup_obj else None

        if valid and dup_tid is None:
            updated_draft = draft.model_copy(
                update={
                    "valid": True,
                    "canonical_hash": chash,
                    "duplicate_of": None,
                    "last_error": None,
                }
            )
            validate_next = "evaluate"
        else:
            new_repairs = draft.repair_count + 1
            reason_text = (
                f"duplicate: 与已有试验 trial_id={dup_tid} 规范等价，请改用不同逻辑"
                if (valid and dup_tid is not None)
                else (err_msg or "DSL 表达式不合法")
            )
            updated_draft = draft.model_copy(
                update={
                    "valid": valid,
                    "canonical_hash": chash,
                    "duplicate_of": dup_tid,
                    "repair_count": new_repairs,
                    "last_error": reason_text,
                }
            )
            validate_next = "code" if new_repairs < cfg.max_repairs else "critic"

        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="validate",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["draft", "validate_next"],
                "valid": bool(valid and dup_tid is None),
                "repair_count": updated_draft.repair_count,
                "error": updated_draft.last_error,
                "kind": "route",
                "route": validate_next,
            },
        )
        return {"draft": updated_draft, "validate_next": validate_next}

    return validate_node

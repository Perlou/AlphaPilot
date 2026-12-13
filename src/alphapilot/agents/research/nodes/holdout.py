"""holdout 节点：读取数据库已批准候选、复核全局 N 并调用内部工具 holdout.evaluate（agents.md §1.3）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from datetime import date
from typing import Any

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.common.evidence import compute_max_cutoff, evidence_level, holdout_verdict, holm_adjust
from alphapilot.agents.research.state import HoldoutResultItem, ResearchState
from alphapilot.tools.errors import HoldoutViolation


def make_holdout_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:  # noqa: PLR0915
    async def holdout_node(state: ResearchState) -> dict[str, Any]:  # noqa: PLR0915
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "holdout")
        deps.emit(
            run_id=run_id, node="holdout", event_type="node_start", payload={"attempt": attempt, "resumed": resumed}
        )
        t0 = time.perf_counter()

        apv_id = state["approvals"].get("holdout")
        apv = deps.stores.approvals.get(apv_id) if apv_id else None
        if apv is None or apv.status != "approved" or not apv.selected_candidate_keys:
            dur = int((time.perf_counter() - t0) * 1000)
            deps.emit(
                run_id=run_id,
                node="holdout",
                event_type="node_end",
                payload={
                    "duration_ms": dur,
                    "updates": ["holdout_trial_ids", "holdout_results"],
                    "n_done": 0,
                    "skipped": [],
                },
            )
            return {"holdout_trial_ids": [], "holdout_results": [], "holdout_skipped": []}

        cand_by_key = {c.key: c for c in state["candidates"]}
        selected_cands = [cand_by_key[k] for k in apv.selected_candidate_keys if k in cand_by_key]

        # 复核当前全局 N 下的显著性（防止等待审批期间 N 增长导致不再显著）
        recheck_map: dict[int, tuple[float, float]] = {}
        if selected_cands:
            tctx_res = deps.tool_ctx(
                run_id=run_id,
                node="holdout",
                profile="research",
                horizon=cfg.horizon,
                sample_every=cfg.sample_every,
            )
            st_res = deps.gateway.call(
                "stats.correct",
                {"trial_ids": [c.trial_id for c in selected_cands]},
                tctx_res,
            )
            if st_res.ok and st_res.data is not None:
                for item in st_res.data["results"]:
                    recheck_map[int(item["trial_id"])] = (float(item["p_holm"]), float(item["q_bh"]))

        raw_evals: list[tuple[Any, dict[str, Any], int]] = []
        skipped: list[dict[str, Any]] = []
        new_errors: list[str] = []

        for cand in selected_cands:
            if cand.trial_id in recheck_map:
                ph, qbh = recheck_map[cand.trial_id]
                if ph >= cfg.critic.p_holm_max and qbh >= cfg.critic.q_bh_max:
                    skipped.append({"key": cand.key, "reason": "n_grew", "message": "全局 N 增长后不再显著"})
                    new_errors.append(f"holdout:n_grew:{cand.key}")
                    continue

            idem_key = f"run:{run_id}:ho:{cand.canonical_hash}"
            tctx_int = deps.tool_ctx(
                run_id=run_id,
                node="holdout",
                profile="internal",
                horizon=cfg.horizon,
                sample_every=cfg.sample_every,
                holdout_limit=cfg.holdout_limit,
                holdout_corr_threshold=cfg.holdout_corr_threshold,
                idempotency_key=idem_key,
            )
            try:
                res = deps.gateway.call_or_raise(
                    "holdout.evaluate",
                    {"approval_id": apv.approval_id, "canonical_hash": cand.canonical_hash},
                    tctx_int,
                )
            except HoldoutViolation as exc:
                skipped.append({"key": cand.key, "reason": exc.code, "message": str(exc)})
                new_errors.append(f"holdout:{exc.code}:{cand.key}")
                continue

            assert res.data is not None  # noqa: S101
            raw_evals.append((cand, res.data, int(res.data["trial_id"])))

        # 按本 run 送检 holdout 集合做 Holm 校正与证据等级/污染标签计算
        distinct_models = deps.router.accounting.distinct_models(run_id)
        max_cut = compute_max_cutoff(
            distinct_models,
            deps.llm_cfg,
            run_kind=cfg.kind,
            cutoff_override=deps.cutoff_override,
        )
        ho_start = date.fromisoformat(cfg.splits.holdout_start)
        ho_end = date.fromisoformat(cfg.splits.holdout_end)
        data_end = date.fromisoformat(cfg.splits.data_end) if cfg.splits.data_end else ho_end
        _ev_lvl, contam = evidence_level(
            "HOLDOUT",
            ho_start,
            ho_end,
            max_cutoff=max_cut,
            approved_at=None,
            split_data_end=data_end,
        )
        eff_contam: Any = contam if contam in ("full", "partial", "none", "unknown") else "unknown"

        p_list = [float(data["metrics"]["p"]) for _, data, _ in raw_evals]
        p_holms = holm_adjust(p_list)

        holdout_results: list[HoldoutResultItem] = []
        ho_trial_ids: list[int] = []
        for (cand, data, ho_tid), p_holm_val in zip(raw_evals, p_holms, strict=True):
            m = data["metrics"]
            verdict = holdout_verdict(cand.ic, float(m["ic"]), p_holm_val)
            ho_trial_ids.append(ho_tid)
            holdout_results.append(
                HoldoutResultItem(
                    key=cand.key,
                    trial_id=ho_tid,
                    is_trial_id=cand.trial_id,
                    canonical_hash=cand.canonical_hash,
                    ic=float(m["ic"]),
                    icir=float(m["icir"]),
                    t=float(m["t"]),
                    p=float(m["p"]),
                    p_holm=float(p_holm_val),
                    n_periods=int(m["n_periods"]),
                    verdict=verdict,
                    evidence_level="PSEUDO_OOS",
                    contamination=eff_contam,
                )
            )
            # 同步更新内存账本中的污染标签，便于审计核对
            rec_obj = deps.stores.ledger.get(ho_tid)
            if rec_obj is not None and rec_obj.contamination != eff_contam:
                object.__setattr__(rec_obj, "contamination", eff_contam)

        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="holdout",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["holdout_trial_ids", "holdout_results", "holdout_skipped"],
                "n_done": len(ho_trial_ids),
                "skipped": skipped,
            },
        )
        out: dict[str, Any] = {
            "holdout_trial_ids": ho_trial_ids,
            "holdout_results": holdout_results,
            "holdout_skipped": skipped,
        }
        if new_errors:
            out["errors"] = new_errors
        return out

    return holdout_node

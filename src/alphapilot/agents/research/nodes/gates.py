"""gate_holdout 与 gate_register 人工审批节点（interrupt/resume，agents.md §5）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from datetime import date, timedelta
from typing import Any, Literal

from langgraph.types import interrupt

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.common.evidence import compute_max_cutoff, evidence_level
from alphapilot.agents.research.facts import registerable_candidates, suggest_factor_name
from alphapilot.agents.research.state import (
    Candidate,
    CandidateCard,
    InterruptPayload,
    ResearchState,
    ResumePayload,
    RunOutcome,
    RunStatus,
)


def _build_candidate_cards(
    state: ResearchState,
    *,
    candidates: list[Candidate],
    include_suggested_name: bool,
) -> list[CandidateCard]:
    hyp_by_hid = {h.hid: h for h in state["hypotheses"]}
    ordered = sorted(candidates, key=lambda c: (not c.eligible, -abs(c.t)))
    cards: list[CandidateCard] = []
    for c in ordered:
        h = hyp_by_hid.get(c.hid)
        fam = h.family if h is not None else "other"
        cards.append(
            CandidateCard(
                candidate_key=c.key,
                expr=c.expr,
                canonical_hash=c.canonical_hash,
                suggested_name=suggest_factor_name(fam, c.canonical_hash) if include_suggested_name else None,
                hypothesis={
                    "statement": h.statement if h is not None else "",
                    "rationale": h.rationale if h is not None else "",
                    "family": fam,
                    "expected_sign": h.expected_sign if h is not None else 1,
                },
                is_metrics={
                    "ic_mean": c.ic,
                    "icir": c.icir,
                    "t": c.t,
                    "p": c.p,
                    "n_periods": c.n_periods,
                    "ic_h1": c.ic_h1,
                    "ic_h2": c.ic_h2,
                    "coverage": c.coverage,
                    "turnover": c.turnover,
                    "sector_share": c.sector_share,
                },
                p_holm=c.p_holm,
                q_bh=c.q_bh,
                dsr=c.dsr,
                n_trials_global=c.ledger_n,
                ledger_watermark=state["ledger_watermark"],
                max_corr={"value": c.max_corr, "with": c.max_corr_with},
                lookahead_ok=c.lookahead_ok,
                hard_fail=list(c.hard_fail),
                warnings=list(c.warnings),
                approvable=c.eligible,
                critic_comment=c.critic_comment,
                trial_id=c.trial_id,
            )
        )
    return cards


def build_interrupt_payload(
    state: ResearchState,
    deps: NodeDeps,
    *,
    gate: Literal["holdout", "register"],
) -> InterruptPayload:
    """构造与 api.md §2.3 / frontend.md §6.4 对齐的确定性审批卡片载荷（不含 interrupt_id）。"""
    cfg = state["cfg"]
    run_id = state["run_id"]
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
    ev_lvl, contam = evidence_level(
        "HOLDOUT",
        ho_start,
        ho_end,
        max_cutoff=max_cut,
        approved_at=None,
        split_data_end=data_end,
    )
    notice = (
        "留出集位于模型知识截止日之前或截止日未知，存在完全/潜在知识污染，仅计为 PSEUDO_OOS。"
        if contam in ("full", "unknown")
        else f"留出集证据等级为 {ev_lvl}，污染标签：{contam}。"
    )
    used_trials, _ = deps.stores.ledger.run_usage(run_id)
    expires_at = (deps.clock.now_utc() + timedelta(hours=cfg.approval_ttl_hours)).isoformat()

    cands = state["candidates"] if gate == "holdout" else registerable_candidates(state)
    cards = _build_candidate_cards(state, candidates=cands, include_suggested_name=(gate == "register"))

    return InterruptPayload(
        gate=gate,
        run_id=run_id,
        goal=state["goal"],
        holdout_limit=cfg.holdout_limit if gate == "holdout" else None,
        snapshot={
            "id": cfg.snapshot_id,
            "is_synthetic": deps.is_synthetic,
            "known_biases": list(deps.known_biases),
        },
        contamination={
            "holdout_end": cfg.splits.holdout_end,
            "max_knowledge_cutoff": max_cut.isoformat() if max_cut is not None else None,
            "expected_evidence_level": ev_lvl,
            "label": contam,
            "notice": notice,
        },
        budget={
            "trials_used": used_trials,
            "trials_max": cfg.budget.max_trials,
            "llm_usd_used": deps.router.accounting.run_spent(run_id),
            "llm_usd_max": cfg.budget.max_llm_usd,
        },
        candidates=cards,
        report_md=state["report_md"] if gate == "register" else None,
        holdout_results=[hr.model_dump() for hr in state["holdout_results"]] if gate == "register" else None,
        expires_at=expires_at,
    )


def _check_resume_consistency(
    resume_raw: Any,
    db_status: str,
    db_selected: tuple[str, ...],
    *,
    run_id: str,
    node: str,
    deps: NodeDeps,
) -> None:
    if not isinstance(resume_raw, dict):
        return
    try:
        parsed = ResumePayload.model_validate(resume_raw)
    except Exception:
        return
    expected_status = {"approve": "approved", "reject": "rejected", "expire": "expired"}[parsed.decision]
    if expected_status != db_status or (db_status == "approved" and set(parsed.selected) != set(db_selected)):
        deps.emit(
            run_id=run_id,
            node=node,
            event_type="guardrail",
            payload={
                "code": "W_RESUME_DB_MISMATCH",
                "message": "resume 载荷与数据库审批记录不一致，以数据库为准",
                "severity": "warn",
            },
        )


def make_gate_holdout_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def gate_holdout(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "gate_holdout")
        deps.emit(
            run_id=run_id,
            node="gate_holdout",
            event_type="node_start",
            payload={"attempt": attempt, "resumed": resumed},
        )
        t0 = time.perf_counter()

        payload = build_interrupt_payload(state, deps, gate="holdout")
        apv = deps.stores.approvals.ensure_pending(
            run_id=run_id,
            gate="holdout",
            round=0,
            payload=payload.model_dump(),
        )
        resume_raw = interrupt({"gate": "holdout", "approval_id": apv.approval_id, **payload.model_dump()})

        # 以数据库审批记录为准（agents.md §5.1）
        db_apv = deps.stores.approvals.get(apv.approval_id)
        assert db_apv is not None  # noqa: S101
        _check_resume_consistency(
            resume_raw,
            db_apv.status,
            db_apv.selected_candidate_keys,
            run_id=run_id,
            node="gate_holdout",
            deps=deps,
        )

        deps.emit(
            run_id=run_id,
            node="gate_holdout",
            event_type="interrupt",
            payload={
                "kind": "resume",
                "gate": "holdout",
                "approval_id": apv.approval_id,
                "decision": db_apv.status,
            },
        )

        merged_apvs = {**state["approvals"], "holdout": apv.approval_id}
        dur = int((time.perf_counter() - t0) * 1000)

        if db_apv.status == "approved" and db_apv.selected_candidate_keys:
            deps.emit(
                run_id=run_id,
                node="gate_holdout",
                event_type="node_end",
                payload={
                    "duration_ms": dur,
                    "updates": ["approvals", "gate_next"],
                    "kind": "route",
                    "route": "holdout",
                },
            )
            return {
                "approvals": merged_apvs,
                "status": RunStatus.running,
                "gate_next": "holdout",
            }

        reason = db_apv.reason or ("审批过期" if db_apv.status == "expired" else "审批人拒绝")
        deps.emit(
            run_id=run_id,
            node="gate_holdout",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["approvals", "outcome", "gate_next"],
                "kind": "route",
                "route": "report",
            },
        )
        return {
            "approvals": merged_apvs,
            "status": RunStatus.running,
            "outcome": RunOutcome.holdout_declined,
            "holdout_declined_reason": reason,
            "gate_next": "report",
        }

    return gate_holdout


def make_gate_register_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:
    async def gate_register(state: ResearchState) -> dict[str, Any]:
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "gate_register")
        deps.emit(
            run_id=run_id,
            node="gate_register",
            event_type="node_start",
            payload={"attempt": attempt, "resumed": resumed},
        )
        t0 = time.perf_counter()

        reg_cands = registerable_candidates(state)
        hyp_by_hid = {h.hid: h for h in state["hypotheses"]}
        propose_items = [
            {
                "trial_id": c.trial_id,
                "name_suggestion": suggest_factor_name(
                    hyp_by_hid[c.hid].family if c.hid in hyp_by_hid else "other",
                    c.canonical_hash,
                ),
                "rationale": (hyp_by_hid[c.hid].rationale if c.hid in hyp_by_hid else c.expr)[:500],
            }
            for c in reg_cands[:5]
        ]

        tctx = deps.tool_ctx(
            run_id=run_id,
            node="gate_register",
            profile="research",
            horizon=cfg.horizon,
            sample_every=cfg.sample_every,
        )
        prop_res = deps.gateway.call_or_raise(
            "registry.propose",
            {"items": propose_items, "report_id": run_id},
            tctx,
        )
        assert prop_res.data is not None  # noqa: S101
        apv_id = str(prop_res.data["approval_id"])

        # 仅在审批仍为 pending 时补全卡片上下文（保留 factor_id/suggested_name，不改动已决审批与 factors）
        payload = build_interrupt_payload(state, deps, gate="register")
        cur_apv = deps.stores.approvals.get(apv_id)
        assert cur_apv is not None  # noqa: S101
        if cur_apv.status == "pending":
            cur_apv.payload["report_md"] = payload.report_md
            cur_apv.payload["holdout_results"] = payload.holdout_results
            cur_apv.payload["snapshot"] = payload.snapshot
            cur_apv.payload["contamination"] = payload.contamination
            cur_apv.payload["budget"] = payload.budget
            cur_apv.payload["expires_at"] = payload.expires_at
            # 为每条 candidate 补充 approvable=True 标记
            for c_item in cur_apv.payload.get("candidates", []):
                if isinstance(c_item, dict):
                    c_item.setdefault("approvable", True)

        resume_raw = interrupt({"gate": "register", "approval_id": apv_id, **payload.model_dump()})

        db_apv = deps.stores.approvals.get(apv_id)
        assert db_apv is not None  # noqa: S101
        _check_resume_consistency(
            resume_raw,
            db_apv.status,
            db_apv.selected_candidate_keys,
            run_id=run_id,
            node="gate_register",
            deps=deps,
        )

        deps.emit(
            run_id=run_id,
            node="gate_register",
            event_type="interrupt",
            payload={
                "kind": "resume",
                "gate": "register",
                "approval_id": apv_id,
                "decision": db_apv.status,
            },
        )

        merged_apvs = {**state["approvals"], "register": apv_id}
        dur = int((time.perf_counter() - t0) * 1000)

        if db_apv.status == "approved" and db_apv.selected_candidate_keys:
            deps.emit(
                run_id=run_id,
                node="gate_register",
                event_type="node_end",
                payload={
                    "duration_ms": dur,
                    "updates": ["approvals", "gate_next"],
                    "kind": "route",
                    "route": "register",
                },
            )
            return {
                "approvals": merged_apvs,
                "status": RunStatus.running,
                "gate_next": "register",
            }

        deps.emit(
            run_id=run_id,
            node="gate_register",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["approvals", "outcome", "status", "gate_next"],
                "kind": "route",
                "route": "end",
            },
        )
        return {
            "approvals": merged_apvs,
            "status": RunStatus.completed,
            "outcome": RunOutcome.register_declined,
            "gate_next": "end",
        }

    return gate_register

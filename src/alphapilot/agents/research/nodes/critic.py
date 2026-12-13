"""critic 节点：确定性统计裁决（R0–R5）+ 可选无数字 LLM 评语（agents.md §1.3, §2.4, §3）。"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Coroutine
from typing import Any

from alphapilot.agents.common.context import PROMPT_VERSIONS, ContextBuilder
from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.state import (
    Candidate,
    CriticRoute,
    Hypothesis,
    ResearchState,
    RunOutcome,
)
from alphapilot.llm.errors import LLMBudgetExceeded, LLMUnavailable
from alphapilot.llm.schemas import CriticComments
from alphapilot.llm.types import CallCtx

_DIGIT_RE = re.compile(r"\d")
_STRUCTURAL_ONLY: frozenset[str] = frozenset({"low_coverage", "max_corr_exceeded", "eval_error"})


def _compute_hard_fail_and_warnings(
    *,
    rec_metrics: dict[str, Any],
    p_holm: float,
    q_bh: float,
    dsr: float,
    expected_sign: int,
    max_corr: float,
    is_synthetic: bool,
    cfg: Any,
) -> tuple[list[str], list[str]]:
    th = cfg.critic
    hard_fail: list[str] = []
    warnings: list[str] = []

    if not bool(rec_metrics.get("lookahead_ok", False)):
        hard_fail.append("lookahead_failed")
    if float(rec_metrics.get("coverage", 0.0)) < th.coverage_min:
        hard_fail.append("low_coverage")
    if abs(max_corr) > th.max_abs_corr:
        hard_fail.append("max_corr_exceeded")
    if p_holm >= th.p_holm_max and q_bh >= th.q_bh_max:
        hard_fail.append("not_significant")

    ic = float(rec_metrics.get("ic", 0.0))
    ic_h1 = float(rec_metrics.get("ic_h1", 0.0))
    ic_h2 = float(rec_metrics.get("ic_h2", 0.0))
    if (ic_h1 > 0 and ic_h2 < 0) or (ic_h1 < 0 and ic_h2 > 0):
        warnings.append("split_sign")
    if dsr < th.dsr_min:
        warnings.append("dsr")
    to = rec_metrics.get("turnover")
    if isinstance(to, (int, float)) and float(to) > th.turnover_max:
        warnings.append("turnover")
    ss = rec_metrics.get("sector_share")
    if isinstance(ss, (int, float)) and float(ss) > th.sector_share_max:
        warnings.append("single_industry")
    if (ic > 0 and expected_sign < 0) or (ic < 0 and expected_sign > 0):
        warnings.append("sign_vs_hypothesis")
    if is_synthetic:
        warnings.append("synthetic")

    return hard_fail, warnings


def _bucket_label(val: float, low: float, high: float) -> str:
    if abs(val) < low:
        return "低"
    if abs(val) < high:
        return "中"
    return "高"


def make_critic_node(deps: NodeDeps) -> Callable[[ResearchState], Coroutine[Any, Any, dict[str, Any]]]:  # noqa: PLR0915
    async def critic(state: ResearchState) -> dict[str, Any]:  # noqa: PLR0912, PLR0915
        run_id = state["run_id"]
        cfg = state["cfg"]
        deps.cancel_token.raise_if_cancelled(run_id)
        attempt, resumed = deps.next_attempt(run_id, "critic")
        deps.emit(
            run_id=run_id, node="critic", event_type="node_start", payload={"attempt": attempt, "resumed": resumed}
        )
        t0 = time.perf_counter()

        hyps: list[Hypothesis] = [h.model_copy(deep=True) for h in state["hypotheses"]]
        cursor = state["cursor"]
        draft = state["draft"]
        unique_tids = list(dict.fromkeys(state["trial_ids"]))

        # 映射 trial_id -> hid
        tid_to_hid: dict[int, int] = {}
        for h in hyps:
            for tid in h.trial_ids:
                tid_to_hid[tid] = h.hid
        hyp_by_hid = {h.hid: h for h in hyps}

        # 1. 全局多重检验校正（只经 stats.correct 工具）
        wm = deps.stores.ledger.watermark()
        ledger_n = deps.stores.ledger.count(window="IS", upto=wm) if wm > 0 else 0
        stats_map: dict[int, dict[str, float]] = {}
        ok_tids = [
            tid
            for tid in unique_tids
            if (rec := deps.stores.ledger.get(tid)) is not None and rec.status == "ok" and rec.metrics is not None
        ]

        tctx = deps.tool_ctx(
            run_id=run_id,
            node="critic",
            profile="research",
            horizon=cfg.horizon,
            sample_every=cfg.sample_every,
        )
        if unique_tids:
            st_res = deps.gateway.call("stats.correct", {"trial_ids": unique_tids, "watermark": wm}, tctx)
            if st_res.ok and st_res.data is not None:
                ledger_n = int(st_res.data["ledger_n"])
                wm = int(st_res.data["watermark"])
                for item in st_res.data["results"]:
                    stats_map[int(item["trial_id"])] = {
                        "p_holm": float(item["p_holm"]),
                        "q_bh": float(item["q_bh"]),
                        "dsr": float(item["dsr"]),
                    }

        # 2. 候选间相关性矩阵（只经 factor.correlate，IS）
        pair_corr: dict[tuple[str, str], float] = {}
        if len(ok_tids) >= 2:
            corr_res = deps.gateway.call(
                "factor.correlate",
                {"items": [{"trial_id": tid} for tid in ok_tids[:10]], "against": "items"},
                tctx,
            )
            if corr_res.ok and corr_res.data is not None:
                labels = list(corr_res.data["labels"])
                mat = corr_res.data["matrix"]
                for i, la in enumerate(labels):
                    for j, lb in enumerate(labels):
                        if i != j:
                            pair_corr[(la, lb)] = float(mat[i][j])

        # 3. 全量重算 candidates（按 |t| 降序，检查排在前面的本 run 候选相关性）
        raw_ok_records = [
            rec for tid in ok_tids if (rec := deps.stores.ledger.get(tid)) is not None and rec.metrics is not None
        ]
        raw_ok_records.sort(key=lambda r: abs(float((r.metrics or {}).get("t", 0.0))), reverse=True)

        candidates: list[Candidate] = []
        accepted_keys: list[str] = []
        for rec in raw_ok_records:
            m = rec.metrics or {}
            key = rec.canonical_hash[:12]
            hid = tid_to_hid.get(rec.trial_id, hyps[cursor].hid if hyps else 1)
            hyp_ref = hyp_by_hid.get(hid)
            exp_sign = hyp_ref.expected_sign if hyp_ref is not None else 1

            st = stats_map.get(rec.trial_id, {"p_holm": 1.0, "q_bh": 1.0, "dsr": 0.0})
            max_corr = float(m.get("max_corr", 0.0))
            max_corr_with: str | None = m.get("max_corr_with")

            # 与排在前面的本 run 可审候选查重相关性
            for prev_key in accepted_keys:
                c_val = pair_corr.get((key, prev_key), 0.0)
                if abs(c_val) > abs(max_corr):
                    max_corr = c_val
                    max_corr_with = prev_key

            hard_fail, warnings = _compute_hard_fail_and_warnings(
                rec_metrics=m,
                p_holm=st["p_holm"],
                q_bh=st["q_bh"],
                dsr=st["dsr"],
                expected_sign=exp_sign,
                max_corr=max_corr,
                is_synthetic=deps.is_synthetic,
                cfg=cfg,
            )
            cand = Candidate(
                key=key,
                trial_id=rec.trial_id,
                hid=hid,
                expr=rec.expr,
                canonical_hash=rec.canonical_hash,
                ic=float(m.get("ic", 0.0)),
                icir=float(m.get("icir", 0.0)),
                t=float(m.get("t", 0.0)),
                p=float(m.get("p", 1.0)),
                n_periods=int(m.get("n_periods", rec.n_periods)),
                ic_h1=float(m.get("ic_h1", 0.0)),
                ic_h2=float(m.get("ic_h2", 0.0)),
                coverage=float(m.get("coverage", 0.0)),
                lookahead_ok=bool(m.get("lookahead_ok", False)),
                max_corr=max_corr,
                max_corr_with=max_corr_with,
                turnover=m.get("turnover"),
                sector_share=m.get("sector_share"),
                p_holm=st["p_holm"],
                q_bh=st["q_bh"],
                dsr=st["dsr"],
                ledger_n=ledger_n,
                hard_fail=hard_fail,
                warnings=warnings,
            )
            candidates.append(cand)
            if cand.eligible:
                accepted_keys.append(key)

        # 4. 更新当前假设状态与 fail_reasons
        validate_exhausted = False
        latest_hard_fail: list[str] = []
        latest_cand: Candidate | None = None
        if hyps and 0 <= cursor < len(hyps):
            cur_hyp = hyps[cursor]
            cur_cands = [c for c in candidates if c.hid == cur_hyp.hid]
            if (
                draft is not None
                and draft.hid == cur_hyp.hid
                and (draft.valid is False or draft.duplicate_of is not None)
            ):
                validate_exhausted = True
                code_str = "duplicate" if draft.duplicate_of is not None else "dsl_invalid"
                if code_str not in cur_hyp.fail_reasons:
                    cur_hyp.fail_reasons.append(code_str)
                cur_hyp.status = "failed"
            elif any(c.eligible for c in cur_cands):
                cur_hyp.status = "candidate"
            elif cur_hyp.trial_ids:
                last_tid = cur_hyp.trial_ids[-1]
                last_rec = deps.stores.ledger.get(last_tid)
                latest_cand = next((c for c in cur_cands if c.trial_id == last_tid), None)
                if last_rec is not None and last_rec.status != "ok":
                    latest_hard_fail = ["eval_error"]
                elif latest_cand is not None:
                    latest_hard_fail = list(latest_cand.hard_fail)
                for r in latest_hard_fail:
                    if r not in cur_hyp.fail_reasons:
                        cur_hyp.fail_reasons.append(r)
                if cur_hyp.n_variants >= cfg.max_variants_per_hypothesis or not (
                    latest_hard_fail and set(latest_hard_fail).issubset(_STRUCTURAL_ONLY)
                ):
                    cur_hyp.status = "failed"

        # 5. R0–R5 确定性路由决策表（agents.md §3.3）
        used_trials, _ = deps.stores.ledger.run_usage(run_id)
        remaining_trials = cfg.budget.max_trials - used_trials
        llm_spent = deps.router.accounting.run_spent(run_id)
        llm_remaining = deps.router.accounting.remaining_normal_usd(run_id)
        has_budget_err = any(e.startswith("budget:") for e in state["errors"])
        n_eligible = sum(1 for c in candidates if c.eligible)

        route: CriticRoute
        rule: str
        outcome: RunOutcome | None = state["outcome"]
        new_cursor = cursor
        next_draft = None

        if used_trials >= cfg.budget.max_trials or has_budget_err or llm_remaining <= 0.0:
            rule = "R0"
            if n_eligible > 0:
                route = "gate_holdout"
            else:
                route = "report"
                outcome = RunOutcome.negative_budget
        elif n_eligible >= cfg.target_candidates:
            rule = "R1"
            route = "gate_holdout"
        elif (
            hyps
            and not validate_exhausted
            and latest_hard_fail
            and set(latest_hard_fail).issubset(_STRUCTURAL_ONLY)
            and hyps[cursor].n_variants < cfg.max_variants_per_hypothesis
            and remaining_trials >= 1
        ):
            rule = "R2"
            route = "revise"
            cur_v = (draft.variant if draft is not None else 0) + 1
            fb_parts: list[str] = []
            if "low_coverage" in latest_hard_fail and latest_cand is not None:
                fb_parts.append(f"coverage={latest_cand.coverage:.2f}<{cfg.critic.coverage_min}")
            if "max_corr_exceeded" in latest_hard_fail and latest_cand is not None:
                with_s = latest_cand.max_corr_with or "library_factor"
                fb_parts.append(f"|corr|={abs(latest_cand.max_corr):.2f}>{cfg.critic.max_abs_corr}，相关对象：{with_s}")
            if "eval_error" in latest_hard_fail:
                fb_parts.append("因子求值出错或有效截面不足")
            next_draft = (
                draft.model_copy(update={"variant": cur_v, "repair_count": 0, "last_error": "；".join(fb_parts)})
                if draft is not None
                else None
            )
        elif cursor + 1 < len(hyps):
            rule = "R3"
            route = "next_hypothesis"
            new_cursor = cursor + 1
            next_draft = None
        elif state["plan_round"] < cfg.max_plan_rounds and remaining_trials >= 2:
            rule = "R4"
            route = "replan"
            next_draft = None
        else:
            rule = "R5"
            if n_eligible > 0:
                route = "gate_holdout"
            else:
                route = "report"
                outcome = RunOutcome.negative_exhausted

        # 6. 仅在路由到 gate_holdout 或 report 且存在候选时，批量调用一次 critic LLM 写无数字评语
        new_steps = dict(state["llm_steps"])
        if route in ("gate_holdout", "report") and candidates:
            summaries = [
                {
                    "key": c.key,
                    "expr": c.expr,
                    "statement": hyp_by_hid[c.hid].statement if c.hid in hyp_by_hid else "",
                    "hard_fail": list(c.hard_fail),
                    "warnings": list(c.warnings),
                    "coverage_level": _bucket_label(c.coverage, cfg.critic.coverage_min, 0.85),
                    "corr_level": _bucket_label(c.max_corr, 0.35, cfg.critic.max_abs_corr),
                    "corr_with": c.max_corr_with,
                }
                for c in candidates
            ]
            step_idx = new_steps.get("critic", 0)
            new_steps["critic"] = step_idx + 1
            try:
                c_msgs = ContextBuilder.build_critic(candidates_summary=summaries)
                comment_out, _meta = await deps.router.complete_structured(
                    "critic",
                    c_msgs,
                    CriticComments,
                    ctx=CallCtx(
                        run_id=run_id,
                        node="critic",
                        role="critic",
                        step=step_idx,
                        prompt_version=PROMPT_VERSIONS["critic"],
                        llm_overrides=dict(cfg.llm_overrides),
                    ),
                )
                by_key = {item.key: item.comment for item in comment_out.comments}
                wildcard = by_key.get("*")
                updated_cands: list[Candidate] = []
                for c in candidates:
                    raw_comment = by_key.get(c.key, wildcard or "")
                    if raw_comment and _DIGIT_RE.search(raw_comment):
                        deps.emit(
                            run_id=run_id,
                            node="critic",
                            event_type="guardrail",
                            payload={
                                "code": "F_DIGIT_IN_COMMENT",
                                "message": f"critic 评语包含数字已清空（candidate={c.key}）",
                                "severity": "warn",
                            },
                        )
                        raw_comment = ""
                    updated_cands.append(c.model_copy(update={"critic_comment": raw_comment}))
                candidates = updated_cands
                llm_spent = deps.router.accounting.run_spent(run_id)
            except (LLMUnavailable, LLMBudgetExceeded) as exc:
                deps.emit(
                    run_id=run_id,
                    node="critic",
                    event_type="error",
                    payload={"exc_type": type(exc).__name__, "message": str(exc)[:500], "handled": True},
                )

        dur = int((time.perf_counter() - t0) * 1000)
        deps.emit(
            run_id=run_id,
            node="critic",
            event_type="node_end",
            payload={
                "duration_ms": dur,
                "updates": ["candidates", "hypotheses", "route", "cursor", "draft", "ledger_watermark"],
                "kind": "route",
                "route": route,
                "rule": rule,
                "n_eligible": n_eligible,
                "ledger_n": ledger_n,
            },
        )
        return {
            "candidates": candidates,
            "hypotheses": hyps,
            "route": route,
            "cursor": new_cursor,
            "draft": next_draft,
            "budget_used": used_trials,
            "ledger_watermark": wm,
            "llm_cost_usd": llm_spent,
            "llm_steps": new_steps,
            "outcome": outcome,
        }

    return critic

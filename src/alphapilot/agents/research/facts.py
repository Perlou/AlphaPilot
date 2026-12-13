"""Research Graph 辅助函数：FactStore 构建与确定性因子建议命名。"""

from __future__ import annotations

import re
from typing import Any

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.common.placeholders import FactStore
from alphapilot.agents.research.state import Candidate, ResearchState


def suggest_factor_name(family: str, canonical_hash: str) -> str:
    """生成满足 `^[a-z][a-z0-9_]{2,40}$` 的确定性 DSL 因子建议名。"""
    clean_fam = re.sub(r"[^a-z0-9_]", "_", family.lower()).strip("_") or "alpha"
    if not clean_fam[0].isalpha():
        clean_fam = f"f_{clean_fam}"
    prefix = clean_fam[:24]
    suffix = re.sub(r"[^a-z0-9]", "", canonical_hash.lower())[:8] or "000000"
    return f"{prefix}_{suffix}"[:40]


def registerable_candidates(state: ResearchState) -> list[Candidate]:
    """返回可进入 gate_register 的候选（完成了 holdout、IS 无 hard_fail、holdout 非 reversed）。"""
    ho_ok_keys = {hr.key for hr in state["holdout_results"] if hr.verdict != "reversed"}
    return [c for c in state["candidates"] if c.eligible and c.key in ho_ok_keys]


def build_fact_store(state: ResearchState, deps: NodeDeps) -> FactStore:
    """从本 run 的 ledger、backtest_repo、accounting 与 state 汇总确定性 FactStore。"""
    cfg = state["cfg"]
    run_id = state["run_id"]

    # 1. 本 run 的 IS trials
    trials_map: dict[str, dict[str, Any]] = {}
    seen_tids = list(dict.fromkeys(state["trial_ids"]))
    for tid in seen_tids:
        rec = deps.stores.ledger.get(tid)
        if rec is None:
            continue
        m = rec.metrics or {}
        trials_map[str(tid)] = {
            "trial_id": rec.trial_id,
            "expr": rec.expr,
            "canonical_hash": rec.canonical_hash,
            "status": rec.status,
            "ic": m.get("ic"),
            "icir": m.get("icir"),
            "t": m.get("t"),
            "p": m.get("p"),
            "n_periods": m.get("n_periods", rec.n_periods),
            "ic_h1": m.get("ic_h1"),
            "ic_h2": m.get("ic_h2"),
            "coverage": m.get("coverage"),
            "lookahead_ok": m.get("lookahead_ok"),
            "max_corr": m.get("max_corr"),
        }

    # 2. Candidates
    cand_map: dict[str, dict[str, Any]] = {}
    for c in state["candidates"]:
        cand_map[c.key] = c.model_dump()

    # 3. Holdouts
    ho_map: dict[str, dict[str, Any]] = {}
    for hr in state["holdout_results"]:
        ho_map[hr.key] = hr.model_dump()

    # 4. Backtests
    bt_map: dict[str, dict[str, Any]] = {}
    for btid in state["backtest_ids"]:
        bt = deps.stores.backtests.get(btid)
        if bt is None:
            continue
        bt_map[btid] = {
            "backtest_id": bt.backtest_id,
            "trial_id": bt.trial_id,
            "window": bt.window,
            **bt.metrics,
        }

    # 5. Distinct models & cutoffs
    distinct_models = deps.router.accounting.distinct_models(run_id)
    models_used: list[dict[str, Any]] = []
    for mid in distinct_models:
        kc = (
            deps.cutoff_override
            if (mid == "scripted" and deps.cutoff_override is not None)
            else deps.llm_cfg.knowledge_cutoff(mid)
        )
        models_used.append({"model": mid, "knowledge_cutoff": kc.isoformat() if kc is not None else None})

    wm = state["ledger_watermark"] or deps.stores.ledger.watermark()
    ledger_n = deps.stores.ledger.count(window="IS", upto=wm) if wm > 0 else 0
    llm_cost = deps.router.accounting.run_spent(run_id)
    used_trials, _ = deps.stores.ledger.run_usage(run_id)

    return FactStore(
        run={
            "run_id": run_id,
            "goal": state["goal"],
            "n_trials": used_trials,
            "max_trials": cfg.budget.max_trials,
            "n_hypotheses": len(state["hypotheses"]),
            "n_candidates": len(state["candidates"]),
            "n_eligible": sum(1 for c in state["candidates"] if c.eligible),
            "llm_cost_usd": llm_cost,
            "outcome": str(state["outcome"] or ""),
        },
        ledger={
            "n_trials": ledger_n,
            "sr_std": 0.0,
        },
        cfg={
            "horizon": cfg.horizon,
            "sample_every": cfg.sample_every,
            "split": cfg.splits.model_dump(),
        },
        snapshot={
            "id": cfg.snapshot_id,
            "n_symbols": deps.n_symbols,
            "date_start": deps.date_start,
            "date_end": deps.date_end,
            "is_synthetic": deps.is_synthetic,
        },
        trials=trials_map,
        candidates=cand_map,
        holdouts=ho_map,
        backtests=bt_map,
        hypotheses=[h.model_dump() for h in state["hypotheses"]],
        known_biases=list(deps.known_biases),
        models_used=models_used,
        holdout_declined_reason=state["holdout_declined_reason"],
        holdout_skipped=list(state["holdout_skipped"]),
    )

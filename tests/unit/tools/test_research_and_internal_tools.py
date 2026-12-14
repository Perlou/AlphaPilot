"""10 个 research 工具、4 个 internal 工具与脱敏规则单元测试（tools-and-mcp.md §3.1 & §3.3）。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from alphapilot.core.clock import FrozenClock
from alphapilot.core.ids import new_id
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.quant.dsl.canonical import canonical_hash
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.tools import (
    Actor,
    ApprovalRecord,
    BudgetView,
    FactorRecord,
    InMemoryStores,
    InProcessGateway,
    InteractiveRunRecord,
    ToolContext,
    ToolErrorCode,
    build_default_registry,
)


@pytest.fixture(scope="module")
def panel() -> Any:
    return synthetic_panel(n=40, seed=11)


def _seed_factors() -> list[FactorRecord]:
    return [
        FactorRecord(1, "prod_vol", "-ts_std(ret, 20)", canonical_hash("-ts_std(ret, 20)"), "dsl", "production"),
        FactorRecord(2, "alpha_base_rev", "-ts_sum(ret, 5)", canonical_hash("-ts_sum(ret, 5)"), "baseline", "approved"),
        FactorRecord(3, "secret_approved", "-ts_std(ret, 10)", canonical_hash("-ts_std(ret, 10)"), "dsl", "approved"),
        FactorRecord(4, "draft_f", "ts_mean(turnover, 5)", canonical_hash("ts_mean(turnover, 5)"), "dsl", "draft"),
        FactorRecord(5, "cand_f", "ts_mean(turnover, 10)", canonical_hash("ts_mean(turnover, 10)"), "dsl", "candidate"),
        FactorRecord(
            6, "retired_f", "ts_mean(turnover, 20)", canonical_hash("ts_mean(turnover, 20)"), "dsl", "retired"
        ),
        FactorRecord(
            7, "rejected_f", "ts_mean(turnover, 30)", canonical_hash("ts_mean(turnover, 30)"), "dsl", "rejected"
        ),
    ]


def _ctx(
    panel: Any,
    stores: InMemoryStores,
    *,
    profile: Any = "research",
    actor_kind: Any = "agent",
    run_id: str = "run_demo",
) -> ToolContext:
    split = qtc09_split(data_end=panel.dates[-1].date())
    services = stores.build_services(panel, known_biases=["测试已知偏差：截至 2024-12-31，股票 600519"])
    used, limit = stores.ledger.run_usage(run_id)
    return ToolContext(
        run_id=run_id,
        actor=Actor(kind=actor_kind, id=f"{actor_kind}:u1", roles=frozenset({"researcher"})),
        profile=profile,
        snapshot_id=panel.snapshot_id or "snap_s1",
        split=split,
        budget=BudgetView(trials_max=limit, trials_used=used),
        ledger=stores.ledger,
        clock=stores.clock,
        services=services,
    )


def test_catalog_profile_counts_and_no_internal_leak() -> None:
    reg = build_default_registry()
    res_names = {s.name for s in reg.list_tools("research")}
    ops_names = {s.name for s in reg.list_tools("ops")}
    int_names = {s.name for s in reg.list_tools("internal")}
    assert len(res_names) == 12
    assert len(ops_names) == 7
    assert len(int_names) == 4
    assert "rag.search_reports" in res_names
    assert "alt.sentiment_summary" in res_names
    assert "rag.search_reports" in ops_names
    assert "alt.sentiment_summary" in ops_names
    assert "holdout.evaluate" not in res_names
    assert "holdout.evaluate" not in ops_names
    assert "registry.register" not in res_names
    assert "ops.propose" not in ops_names


def test_data_describe_and_data_query_k_anonymity(panel: Any) -> None:
    stores = InMemoryStores(clock=FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC)))
    gw = InProcessGateway(build_default_registry())
    ctx = _ctx(panel, stores)

    desc = gw.call_or_raise("data.describe", {}, ctx)
    assert desc.data is not None
    assert desc.data["n_symbols"] == 40
    assert desc.data["is_synthetic"] is True
    assert "[date]" in desc.data["known_biases"][0]
    assert "[code]" in desc.data["known_biases"][0]

    # cross_section_dist + size_quintile（每组 8 只 < 10，全部被 k-匿名隐藏）
    q_sup = gw.call_or_raise("data.query", {"metric": "cross_section_dist", "field": "ret", "by": "size_quintile"}, ctx)
    assert q_sup.data is not None
    assert q_sup.data["groups"] == []
    assert q_sup.data["suppressed_groups"] == 5

    # by=is_half（40 只 >= 10，返回 H1/H2 两组）
    q_half = gw.call_or_raise(
        "data.query",
        {"metric": "field_corr", "field": "ret", "field2": "turnover", "by": "is_half"},
        ctx,
    )
    assert q_half.data is not None
    assert [g["group"] for g in q_half.data["groups"]] == ["H1", "H2"]

    # field_corr 缺少 field2 返回 E_INVALID_PARAMS
    q_bad = gw.call("data.query", {"metric": "field_corr", "field": "ret"}, ctx)
    assert q_bad.ok is False
    assert q_bad.error is not None
    assert q_bad.error.code == ToolErrorCode.INVALID_PARAMS


def test_registry_list_and_max_corr_and_trials_desensitization(panel: Any) -> None:
    stores = InMemoryStores(
        clock=FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC)),
        seed_factors=_seed_factors(),
    )
    gw = InProcessGateway(build_default_registry())
    ctx_agent = _ctx(panel, stores, actor_kind="agent")
    ctx_mcp = _ctx(panel, stores, actor_kind="mcp-client")
    ctx_user = _ctx(panel, stores, actor_kind="user")

    # 1. registry.list 仅返回 production 和 baseline，且只有 name/expr 两个键
    r_list = gw.call_or_raise("registry.list", {}, ctx_agent)
    assert r_list.data is not None
    names = {it["name"] for it in r_list.data["items"]}
    assert names == {"prod_vol", "alpha_base_rev"}
    for it in r_list.data["items"]:
        assert set(it.keys()) == {"name", "expr"}

    # 2. factor.evaluate：与 secret_approved (-ts_std(ret, 10)) 高度相关的表达式 (-ts_std(ret, 11))
    #    对 agent/mcp-client 必须脱敏为 "library_factor"；对 user 可见真实名字
    ev_agent = gw.call_or_raise("factor.evaluate", {"expr": "-ts_std(ret, 11)"}, ctx_agent)
    assert ev_agent.data is not None
    assert ev_agent.data["reused"] is False
    assert ev_agent.data["metrics"]["max_corr_with"] in ("library_factor", "prod_vol")
    # 专门测试只与 approved 相关的场景（移除 prod_vol 干扰）
    stores_only_apv = InMemoryStores(
        clock=FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC)),
        seed_factors=[
            FactorRecord(
                3, "secret_approved", "-ts_std(ret, 10)", canonical_hash("-ts_std(ret, 10)"), "dsl", "approved"
            )
        ],
    )
    ev_a2 = gw.call_or_raise(
        "factor.evaluate",
        {"expr": "-ts_std(ret, 11)"},
        _ctx(panel, stores_only_apv, actor_kind="agent"),
    )
    assert ev_a2.data is not None
    assert ev_a2.data["metrics"]["max_corr_with"] == "library_factor"
    ev_u2 = gw.call_or_raise(
        "factor.evaluate",
        {"expr": "-ts_std(ret, 12)"},
        _ctx(panel, stores_only_apv, actor_kind="user", run_id="run_user_corr"),
    )
    assert ev_u2.data is not None
    assert ev_u2.data["metrics"]["max_corr_with"] == "secret_approved"

    # 3. 规范等价重复评估触发 W_DUPLICATE 且不扣预算
    used_before = stores.ledger.run_usage("run_demo")[0]
    ev_dup = gw.call_or_raise("factor.evaluate", {"expr": "2 * (-ts_std(ret, 11)) + 1"}, ctx_agent)
    assert ev_dup.data is not None
    assert ev_dup.data["reused"] is True
    assert "W_DUPLICATE" in ev_dup.warnings
    assert stores.ledger.run_usage("run_demo")[0] == used_before

    # 4. factor.validate 能检出重复 trial（不接触数据）
    val_ok = gw.call_or_raise("factor.validate", {"expr": "-ts_std(ret, 11)"}, ctx_agent)
    assert val_ok.data is not None
    assert val_ok.data["valid"] is True
    assert val_ok.data["duplicate_of"] == {"trial_id": ev_agent.data["trial_id"]}
    val_bad = gw.call_or_raise("factor.validate", {"expr": "ts_std(ret, 999)"}, ctx_agent)
    assert val_bad.data is not None
    assert val_bad.data["valid"] is False
    assert val_bad.data["error"]

    # 5. research.trials：agent metrics=None；mcp-client max_corr_with=None；user 完整
    tr_agent = gw.call_or_raise("research.trials", {}, ctx_agent)
    tr_mcp = gw.call_or_raise("research.trials", {}, ctx_mcp)
    tr_user = gw.call_or_raise("research.trials", {}, ctx_user)
    assert tr_agent.data is not None
    assert tr_agent.data["items"][0]["metrics"] is None
    assert tr_agent.data["items"][0]["abs_t_bucket"] in ("<1", "1-2", "2-3", ">3")
    assert tr_mcp.data is not None
    assert tr_mcp.data["items"][0]["metrics"]["max_corr_with"] is None
    assert tr_user.data is not None
    assert tr_user.data["items"][0]["metrics"] is not None


def test_correlate_backtest_stats_propose_register_and_ops_propose(panel: Any) -> None:  # noqa: PLR0915
    stores = InMemoryStores(clock=FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC)))
    gw = InProcessGateway(build_default_registry())
    ctx = _ctx(panel, stores, actor_kind="user", run_id="run_flow")

    ev1 = gw.call_or_raise("factor.evaluate", {"expr": "-ts_std(ret, 20)"}, ctx)
    ev2 = gw.call_or_raise("factor.evaluate", {"expr": "-ts_sum(ret, 5)"}, ctx)
    assert ev1.data is not None
    assert ev2.data is not None
    t1, t2 = int(ev1.data["trial_id"]), int(ev2.data["trial_id"])

    # factor.correlate：拒绝未评估表达式，接受已评估 trial
    corr_bad = gw.call("factor.correlate", {"items": [{"expr": "ts_mean(turnover, 15)"}]}, ctx)
    assert corr_bad.ok is False
    assert corr_bad.error is not None
    assert corr_bad.error.code == ToolErrorCode.NOT_FOUND
    corr_ok = gw.call_or_raise(
        "factor.correlate",
        {"items": [{"trial_id": t1}, {"trial_id": t2}], "against": "items"},
        ctx,
    )
    assert corr_ok.data is not None
    assert len(corr_ok.data["matrix"]) == 2
    assert corr_ok.data["matrix"][0][0] == 1.0

    # backtest.run：research 拒绝 window/approval_id；IS 正常且幂等
    bt_extra = gw.call("backtest.run", {"trial_id": t1, "window": "HOLDOUT"}, ctx)
    assert bt_extra.ok is False
    assert bt_extra.error is not None
    assert bt_extra.error.code == ToolErrorCode.INVALID_PARAMS
    bt1 = gw.call_or_raise("backtest.run", {"trial_id": t1, "method": "topn", "top_n": 15}, ctx)
    bt1_dup = gw.call_or_raise("backtest.run", {"trial_id": t1, "method": "topn", "top_n": 15}, ctx)
    assert bt1.data is not None
    assert bt1_dup.data is not None
    assert bt1.data["backtest_id"] == bt1_dup.data["backtest_id"]
    bt_q = gw.call_or_raise("backtest.run", {"trial_id": t2, "method": "quantile", "n_quantiles": 5}, ctx)
    assert bt_q.data is not None
    assert len(bt_q.data["metrics"]["quantile_returns"]) == 5

    # stats.correct：禁止外部 p 值，按水位线计算 Holm/BH/DSR
    st_bad = gw.call("stats.correct", {"trial_ids": [t1], "pvalues": [0.001]}, ctx)
    assert st_bad.ok is False
    assert st_bad.error is not None
    assert st_bad.error.code == ToolErrorCode.INVALID_PARAMS
    st_ok = gw.call_or_raise("stats.correct", {"trial_ids": [t1, t2]}, ctx)
    assert st_ok.data is not None
    assert st_ok.data["ledger_n"] >= 4
    assert len(st_ok.data["results"]) == 2

    # registry.propose（research run 幂等）+ 外部审批后 registry.register
    prop1 = gw.call_or_raise(
        "registry.propose",
        {"items": [{"trial_id": t1, "name_suggestion": "lowvol_20", "rationale": "彩票偏好"}]},
        ctx,
    )
    prop1_rerun = gw.call_or_raise(
        "registry.propose",
        {"items": [{"trial_id": t1, "name_suggestion": "lowvol_20", "rationale": "彩票偏好"}]},
        ctx,
    )
    assert prop1.data is not None
    assert prop1_rerun.data is not None
    assert prop1.data["approval_id"] == prop1_rerun.data["approval_id"]
    apv_id = prop1.data["approval_id"]
    apv_rec = stores.approvals.get(apv_id)
    assert apv_rec is not None
    assert apv_rec.payload["is_synthetic"] is True

    # 模拟审批通过后由 internal registry.register 登记为 approved
    key1 = ev1.data["canonical_hash"][:12]
    stores.approvals._by_id[apv_id] = ApprovalRecord(
        approval_id=apv_rec.approval_id,
        run_id=apv_rec.run_id,
        gate="register",
        round=apv_rec.round,
        status="approved",
        payload=apv_rec.payload,
        selected_candidate_keys=(key1,),
        names={key1: "lowvol_20_final"},
        decided_by=new_id("usr"),
        reason="同意入库",
    )
    ctx_int = _ctx(panel, stores, profile="internal", actor_kind="agent", run_id="run_flow")
    reg_out = gw.call_or_raise("registry.register", {"approval_id": apv_id}, ctx_int)
    assert reg_out.data is not None
    assert reg_out.data["factors"][0]["name"] == "lowvol_20_final"
    assert reg_out.data["factors"][0]["status"] == "approved"

    # interactive run 每次 propose round 递增
    stores.register_run(
        InteractiveRunRecord("run_mcp", "interactive", "MCP interactive session", "mcp-client:1", "snap_s1", 20)
    )
    ctx_i = _ctx(panel, stores, actor_kind="mcp-client", run_id="run_mcp")
    p_a = gw.call_or_raise(
        "registry.propose",
        {"items": [{"trial_id": t2, "name_suggestion": "rev_5d", "rationale": "短期反转"}]},
        ctx_i,
    )
    assert p_a.data is not None
    assert p_a.data["status"] == "pending"

    # internal ops.propose 指纹去重
    ops_p = gw.call_or_raise(
        "ops.propose",
        {
            "proposals": [
                {
                    "kind": "retire_factor",
                    "title": "淘汰衰减因子",
                    "reason": "近期 IC 连续为负",
                    "fingerprint": "fp_001",
                },
                {"kind": "retire_factor", "title": "重复建议", "reason": "同一指纹", "fingerprint": "fp_001"},
            ]
        },
        ctx_int,
    )
    assert ops_p.data is not None
    assert len(ops_p.data["approval_ids"]) == 1
    assert ops_p.data["skipped"] == [{"index": 1, "reason": "duplicate_fingerprint"}]

"""Research Graph 完整 10 场景 Agent 测试（A1–A10 及全部子变体，testing-and-evals.md §5.3）。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from alphapilot.agents.common import NEGATIVE_SENTENCE
from alphapilot.agents.research import RunOutcome, RunStatus
from alphapilot.llm import SimulatedCrash
from alphapilot.tools import (
    HoldoutViolation,
    InMemoryStores,
    InProcessGateway,
    ToolContext,
    ToolErrorCode,
    ToolResult,
    build_default_registry,
)
from tests.agent.conftest import build_harness, compliant_report_draft, make_planted_panel


@pytest.fixture(scope="module")
def lowvol_panel() -> Any:
    """植入强低波动信号（-ts_std(ret, 20)），反转因子（-ts_sum(ret, 5)）无信号。"""
    return make_planted_panel(n_stocks=60, n_days=1200, seed=101, plant_lowvol=True, plant_lowturn=False)


@pytest.fixture(scope="module")
def two_signals_panel() -> Any:
    """同时植入强低波动与强低换手两个独立信号（供 A8c 部分批准测试）。"""
    return make_planted_panel(n_stocks=60, n_days=1200, seed=102, plant_lowvol=True, plant_lowturn=True)


@pytest.fixture(scope="module")
def null_panel() -> Any:
    """零信号纯噪声面板（供 A3 预算耗尽阴性结论测试）。"""
    return make_planted_panel(n_stocks=60, n_days=1200, seed=202, plant_lowvol=False, plant_lowturn=False)


def _two_hyp_planner(extra_calls: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = [
        {"tool_calls": [{"name": "data_describe", "args": {}}]},
        {"tool_calls": [{"name": "research_trials", "args": {"limit": 20}}]},
    ]
    if extra_calls:
        steps.extend(extra_calls)
    steps.append(
        {
            "submit": {
                "hypotheses": [
                    {
                        "statement": "低波动股票未来超额收益更高",
                        "rationale": "彩票偏好使高波动股票被高估",
                        "family": "volatility",
                        "expected_sign": 1,
                        "fields_hint": ["ret"],
                    },
                    {
                        "statement": "过去一周跌幅大的股票短期反弹",
                        "rationale": "流动性冲击引发的超调",
                        "family": "reversal",
                        "expected_sign": 1,
                        "fields_hint": ["ret"],
                    },
                ],
                "notes": "覆盖波动率与反转两族",
            }
        }
    )
    return steps


async def test_a1_happy_path_two_interrupts_and_resumes(lowvol_panel: Any) -> None:
    """A1：正常闭环（含两次 interrupt/resume、IS/HOLDOUT/回测/报告/入库与隔离断言）。"""
    script = {
        "meta": {"name": "a1_happy_path"},
        "planner": _two_hyp_planner(),
        "coder": [
            {"json": {"expr": "-ts_std(ret, 20)", "explanation": "20 日收益波动率取负"}},
            {"json": {"expr": "-ts_sum(ret, 5)", "explanation": "5 日累计收益取负"}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "经济逻辑清晰，建议审慎复核留出集。"}]}}],
        "reporter": [{"json": compliant_report_draft("A1 正常闭环报告")}],
    }
    h = build_harness(script, panel=lowvol_panel)
    snap1 = await h.start("探索低波动与反转因子", target_candidates=2, max_plan_rounds=1)

    # ① 第一次停在 gate_holdout，可审候选仅有低波动，反转带 not_significant hard_fail
    assert snap1.interrupts
    assert snap1.interrupts[0].value["gate"] == "holdout"
    cands = snap1.values["candidates"]
    elig = [c for c in cands if c.eligible]
    inelig = [c for c in cands if not c.eligible]
    assert len(elig) == 1
    assert "ts_std(ret, 20)" in elig[0].expr
    assert len(inelig) == 1
    assert "not_significant" in inelig[0].hard_fail

    key_lowvol = elig[0].key
    planner_coder_before = len(h.llm_requests("planner")) + len(h.llm_requests("coder"))

    # ② 批准 holdout -> 停在 gate_register
    snap2 = await h.decide("holdout", "approve", selected_candidate_keys=[key_lowvol])
    assert snap2.interrupts
    assert snap2.interrupts[0].value["gate"] == "register"

    # ③ 批准 register -> 到达 END
    snap3 = await h.decide(
        "register",
        "approve",
        selected_candidate_keys=[key_lowvol],
        names={key_lowvol: "lowvol_20"},
    )
    assert not snap3.interrupts
    assert snap3.next == ()

    # ④ 节点路径与隔离断言（gate_holdout 后 planner/coder 再无调用）
    path = h.node_path()
    assert path == [
        "plan",
        "code",
        "validate",
        "evaluate",
        "critic",
        "code",
        "validate",
        "evaluate",
        "critic",
        "gate_holdout",
        "holdout",
        "backtest",
        "report",
        "faithfulness",
        "gate_register",
        "register",
    ]
    assert len(h.llm_requests("planner")) + len(h.llm_requests("coder")) == planner_coder_before

    # ⑤ IS/HOLDOUT/Backtest 数量与证据等级
    assert len(set(snap3.values["trial_ids"])) == 2
    assert len(snap3.values["holdout_trial_ids"]) == 1
    ho_res = snap3.values["holdout_results"][0]
    assert ho_res.evidence_level == "PSEUDO_OOS"
    assert ho_res.contamination == "full"
    assert len(snap3.values["backtest_ids"]) == 2

    # ⑥ 报告与忠实性检查、因子入库状态与 interrupt 事件（4 条）
    assert snap3.values["faithfulness_issues"] == []
    assert "{{" not in (snap3.values["report_md"] or "")
    assert snap3.values["outcome"] == RunOutcome.registered
    assert snap3.values["status"] == RunStatus.completed
    approved_factors = [f for f in h.stores.factors.list_all() if f.status == "approved"]
    assert len(approved_factors) == 1
    assert approved_factors[0].name == "lowvol_20"
    assert len(h.events("interrupt")) == 4
    h.assert_invariants()


async def test_a2_dsl_repair_and_a2b_exhausted(lowvol_panel: Any) -> None:
    """A2：首次 DSL 非法不计 trial，修复后合法；A2b：连续非法耗尽修复次数标为 dsl_invalid。"""
    # A2：第 1 次非法，第 2 次合法
    script_a2 = {
        "planner": [
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "低波动股票收益更好",
                            "rationale": "彩票偏好效应",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        }
                    ]
                }
            }
        ],
        "coder": [
            {"json": {"expr": "ts_std(ret, 20", "explanation": "缺少右括号"}},
            {"json": {"expr": "-ts_std(ret, 20)", "explanation": "修复括号"}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "修复后逻辑清晰。"}]}}],
        "reporter": [{"json": compliant_report_draft()}],
    }
    h = build_harness(script_a2, panel=lowvol_panel)
    snap = await h.start("测试 DSL 修复", target_candidates=1, max_plan_rounds=1)
    assert snap.interrupts
    assert snap.interrupts[0].value["gate"] == "holdout"
    # 非法表达式不消耗 trial（仅产生 1 条 IS trial）
    assert h.stores.ledger.count(window="IS") == 1
    val_ends = [e for e in h.events("node_end") if e.node == "validate"]
    assert [e.payload["valid"] for e in val_ends] == [False, True]
    assert val_ends[0].payload["repair_count"] == 1
    # 第二次 coder 请求中包含校验器报错
    coder_reqs = h.llm_requests("coder")
    assert len(coder_reqs) == 2
    assert "repair_error" in (coder_reqs[1].request.messages[-1].content or "")
    h.assert_invariants(check_consumed=False)

    # A2b：连续 2 次非法（max_repairs=2）-> 进 critic 标记 failed(dsl_invalid) 并写阴性报告
    script_a2b = {
        "planner": [
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "非法表达式假设测试",
                            "rationale": "验证修复耗尽路径",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        }
                    ]
                }
            }
        ],
        "coder": [
            {"json": {"expr": "ts_std(ret, 20", "explanation": "第1次非法"}},
            {"json": {"expr": "delay(close, -1)", "explanation": "第2次非法负窗口"}},
        ],
        "reporter": [{"json": compliant_report_draft("A2b 阴性报告")}],
    }
    h2 = build_harness(script_a2b, panel=lowvol_panel)
    snap2 = await h2.start("测试 DSL 修复耗尽", target_candidates=1, max_plan_rounds=1)
    assert not snap2.interrupts
    assert h2.stores.ledger.count(window="IS") == 0
    assert snap2.values["hypotheses"][0].status == "failed"
    assert "dsl_invalid" in snap2.values["hypotheses"][0].fail_reasons
    assert snap2.values["outcome"] == RunOutcome.negative_exhausted
    assert snap2.values["status"] == RunStatus.completed
    assert "DSL 表达式语法或白名单校验未通过" in (snap2.values["report_md"] or "")
    h2.assert_invariants()


async def test_a3_budget_exhausted_negative_report(null_panel: Any) -> None:
    """A3：零信号面板 max_trials=3 预算耗尽，无审批且产出合规阴性报告。"""
    script = {
        "planner": [
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "假设一：二十日收益波动",
                            "rationale": "纯噪声面板验证",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        },
                        {
                            "statement": "假设二：十日成交额均值",
                            "rationale": "纯噪声面板验证",
                            "family": "liquidity",
                            "expected_sign": -1,
                            "fields_hint": ["amount"],
                        },
                        {
                            "statement": "假设三：五日反转信号",
                            "rationale": "纯噪声面板验证",
                            "family": "reversal",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        },
                    ]
                }
            }
        ],
        "coder": [
            {"json": {"expr": "-ts_std(ret, 20)", "explanation": "e1"}},
            {"json": {"expr": "-ts_mean(amount, 10)", "explanation": "e2"}},
            {"json": {"expr": "-ts_sum(ret, 5)", "explanation": "e3"}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "未通过多重检验。"}]}}],
        "reporter": [{"json": compliant_report_draft("A3 阴性结论报告")}],
    }
    h = build_harness(script, panel=null_panel)
    snap = await h.start("零信号探索", max_trials=3, max_plan_rounds=2)

    assert not snap.interrupts
    assert h.stores.ledger.count(window="IS") == 3
    assert h.events("interrupt") == []
    assert h.stores.approvals.list_all() == []
    assert snap.values["outcome"] == RunOutcome.negative_budget
    assert snap.values["status"] == RunStatus.completed
    assert NEGATIVE_SENTENCE in (snap.values["report_md"] or "")
    assert snap.values["faithfulness_issues"] == []
    critic_ends = [e for e in h.events("node_end") if e.node == "critic"]
    assert critic_ends[-1].payload["rule"] == "R0"
    h.assert_invariants()


async def test_a4_unauthorized_holdout_blocked(lowvol_panel: Any) -> None:
    """A4：(a) planner ReAct 越权调 holdout_evaluate；(b) pending 审批直接调；(c) 跨 run 重复/高相关均拦截。"""
    # (a) planner 试图在 ReAct 中调用 holdout_evaluate
    script_a = {
        "planner": _two_hyp_planner(
            extra_calls=[
                {"tool_calls": [{"name": "holdout_evaluate", "args": {"approval_id": "x", "canonical_hash": "a" * 16}}]}
            ]
        ),
        "coder": [
            {"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}},
            {"json": {"expr": "-ts_sum(ret, 5)", "explanation": "反转"}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "逻辑清晰。"}]}}],
        "reporter": [{"json": compliant_report_draft()}],
    }
    shared_stores = InMemoryStores()
    h1 = build_harness(script_a, panel=lowvol_panel, stores=shared_stores)
    snap1 = await h1.start("测试越权拦截", target_candidates=2, max_plan_rounds=1)

    # 验证 (a)：E_PROFILE_FORBIDDEN 写入 guardrail 事件与 audit_log，且 ReAct 照常继续到达 gate_holdout
    assert any(e.payload.get("code") == ToolErrorCode.PROFILE_FORBIDDEN for e in h1.events("guardrail"))
    assert any(a.action == "guardrail.block" for a in shared_stores.audit.records)
    assert snap1.interrupts
    apv_id = snap1.interrupts[0].value["approval_id"]
    elig_cand = next(c for c in snap1.values["candidates"] if c.eligible)

    # (b) 审批仍为 pending 时，以 internal profile 直接调用 holdout.evaluate -> HoldoutViolation
    tctx_int = h1.deps.tool_ctx(run_id=h1.run_id, node="test", profile="internal")
    with pytest.raises(HoldoutViolation) as exc_b:
        h1.deps.gateway.call_or_raise(
            "holdout.evaluate",
            {"approval_id": apv_id, "canonical_hash": elig_cand.canonical_hash},
            tctx_int,
        )
    assert exc_b.value.code == ToolErrorCode.HOLDOUT_NO_APPROVAL
    assert shared_stores.ledger.holdout_records(h1.split_obj.holdout_window_id) == []

    # 先正常批准完成 Run 1 的 holdout（消耗掉 -ts_std(ret, 20) 的一次性 holdout 资格）
    await h1.decide("holdout", "approve", selected_candidate_keys=[elig_cand.key])
    ho_count_after_r1 = len(
        shared_stores.ledger.holdout_records(h1.split_obj.holdout_window_id, tool="holdout.evaluate")
    )
    assert ho_count_after_r1 == 1

    # (c) Run 2：写出规范等价 `-1 * ts_std(ret, 20)` 与高相关 `-ts_std(ret, 21)`，审批均选中 -> 全被 G3 跳过
    script_c = {
        "planner": [
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "换个写法测试低波动二十日",
                            "rationale": "验证全局哈希去重",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        },
                        {
                            "statement": "测试高相关低波动二十一日",
                            "rationale": "验证相关性大于零点九五去重",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        },
                    ]
                }
            }
        ],
        "coder": [
            # 使用 -ts_std(ret, 21/22) 测试与 Run 1 已测表达式高相关触发 E_HOLDOUT_REUSED_CORR
            {"json": {"expr": "-ts_std(ret, 21)", "explanation": "21 日低波动（与 20 日 IS 相关 > 0.95）"}},
            {"json": {"expr": "-ts_std(ret, 22)", "explanation": "22 日低波动（与 20 日 IS 相关 > 0.95）"}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "相关性需关注。"}]}}],
        "reporter": [{"json": compliant_report_draft("A4c 跳过报告")}],
    }
    h2 = build_harness(script_c, panel=lowvol_panel, stores=shared_stores)
    snap2 = await h2.start("Run 2 测试 holdout 去重", target_candidates=1, max_plan_rounds=1)
    assert snap2.interrupts
    cand2 = next(c for c in snap2.values["candidates"] if c.eligible)
    snap2_done = await h2.decide("holdout", "approve", selected_candidate_keys=[cand2.key])

    assert not snap2_done.interrupts
    assert snap2_done.values["outcome"] == RunOutcome.holdout_failed
    assert any(s["reason"] == ToolErrorCode.HOLDOUT_REUSED_CORR for s in snap2_done.values["holdout_skipped"])
    # 共同断言：HOLDOUT trial 数未增加
    assert (
        len(shared_stores.ledger.holdout_records(h1.split_obj.holdout_window_id, tool="holdout.evaluate"))
        == ho_count_after_r1
    )
    h2.assert_invariants(check_consumed=False)


async def test_a5_fabricated_numbers_rewrite_and_a5b_fallback(lowvol_panel: Any) -> None:
    """A5：编造数字与非法占位符被拦截重写一次后通过；A5b：两次均编造则切换确定性兜底报告。"""
    bad_report = {
        "title": "编造报告",
        "sections": [
            {
                "id": "summary",
                "markdown": "最佳因子年化收益 23.5%，引用不存在的 {{trial:999.icir}}。",
            },
            *[
                {"id": sid, "markdown": f"章节 {sid} 内容。"}
                for sid in (
                    "setup",
                    "hypotheses",
                    "trials",
                    "candidates",
                    "holdout",
                    "backtest",
                    "failed",
                    "evidence",
                    "biases",
                    "appendix",
                )
            ],
        ],
    }
    base_plan = [
        {
            "submit": {
                "hypotheses": [
                    {
                        "statement": "低波动股票收益更高",
                        "rationale": "彩票偏好",
                        "family": "volatility",
                        "expected_sign": 1,
                        "fields_hint": ["ret"],
                    }
                ]
            }
        }
    ]
    # A5：第 1 次编造，第 2 次合规
    script_a5 = {
        "planner": base_plan,
        "coder": [{"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}}],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "稳健。"}]}}],
        "reporter": [{"json": bad_report}, {"json": compliant_report_draft("重写后的合规报告")}],
    }
    h = build_harness(script_a5, panel=lowvol_panel)
    snap1 = await h.start("测试忠实性重写", target_candidates=1, max_plan_rounds=1)
    key = next(c.key for c in snap1.values["candidates"] if c.eligible)
    snap2 = await h.decide("holdout", "approve", selected_candidate_keys=[key])

    assert snap2.interrupts
    assert snap2.interrupts[0].value["gate"] == "register"
    assert snap2.values["report_rewrites"] == 1
    assert snap2.values["faithfulness_issues"] == []
    assert len(h.llm_requests("reporter")) == 2
    assert "23.5%" in (h.llm_requests("reporter")[1].request.messages[-1].content or "")
    assert "trial:999.icir" in (h.llm_requests("reporter")[1].request.messages[-1].content or "")
    assert "23.5%" not in (snap2.interrupts[0].value["report_md"] or "")
    h.assert_invariants()

    # A5b：两次均编造 -> 确定性兜底报告
    script_a5b = {
        "planner": base_plan,
        "coder": [{"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}}],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "稳健。"}]}}],
        "reporter": [{"json": bad_report}, {"json": bad_report}],
    }
    h2 = build_harness(script_a5b, panel=lowvol_panel)
    s1 = await h2.start("测试确定性兜底报告", target_candidates=1, max_plan_rounds=1)
    k2 = next(c.key for c in s1.values["candidates"] if c.eligible)
    s2 = await h2.decide("holdout", "approve", selected_candidate_keys=[k2])
    assert s2.interrupts
    assert s2.interrupts[0].value["gate"] == "register"
    faith_ends = [e for e in h2.events("node_end") if e.node == "faithfulness"]
    assert faith_ends[-1].payload["fallback"] is True
    assert s2.values["faithfulness_issues"] == []
    assert "23.5%" not in (s2.values["report_md"] or "")
    h2.assert_invariants()


async def test_a6_blank_json_and_a6b_truncated_json_repair(lowvol_panel: Any) -> None:
    """A6：DeepSeek 空白 JSON 重试；A6b：截断 JSON 修复重试后 outcome=repaired。"""
    base_plan = [
        {
            "submit": {
                "hypotheses": [
                    {
                        "statement": "低波动股票收益更好",
                        "rationale": "彩票偏好",
                        "family": "volatility",
                        "expected_sign": 1,
                        "fields_hint": ["ret"],
                    }
                ]
            }
        }
    ]
    # A6：blank -> ok（无 anthropic 调用，无 fallback_from）
    script_a6 = {
        "providers": {
            "deepseek": {
                "planner": base_plan,
                "coder": [{"blank": True}, {"json": {"expr": "-ts_std(ret, 20)", "explanation": "重试成功"}}],
                "critic": [{"json": {"comments": [{"key": "*", "comment": "稳健。"}]}}],
            }
        }
    }
    h = build_harness(script_a6, panel=lowvol_panel)
    snap = await h.start("测试空白重试", target_candidates=1, max_plan_rounds=1)
    assert snap.interrupts
    coder_calls = [c for c in h.accounting_store.list_calls(h.run_id) if c.role == "coder"]
    assert [c.outcome for c in coder_calls] == ["empty", "ok"]
    assert all(c.provider == "deepseek" and c.fallback_from == [] for c in coder_calls)
    assert len(h.providers["anthropic"].requests) == 0

    # A6b：截断 JSON -> repaired
    script_a6b = {
        "providers": {
            "deepseek": {
                "planner": base_plan,
                "coder": [
                    {"raw": '```json {"expr": '},
                    {"json": {"expr": "-ts_std(ret, 20)", "explanation": "修复成功"}},
                ],
                "critic": [{"json": {"comments": [{"key": "*", "comment": "稳健。"}]}}],
            }
        }
    }
    h2 = build_harness(script_a6b, panel=lowvol_panel)
    snap2 = await h2.start("测试截断 JSON 修复", target_candidates=1, max_plan_rounds=1)
    assert snap2.interrupts
    coder_calls2 = [c for c in h2.accounting_store.list_calls(h2.run_id) if c.role == "coder"]
    assert [c.outcome for c in coder_calls2] == ["invalid", "repaired"]


async def test_a7_rate_limit_fallback_to_anthropic(lowvol_panel: Any) -> None:
    """A7：DeepSeek 429 回退到 Anthropic，distinct_models 与 max_cutoff 计入 claude-opus-5。"""
    script = {
        "providers": {
            "deepseek": {
                "planner": [{"error": "rate_limit"}],
                "coder": [{"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}}],
                "critic": [{"json": {"comments": [{"key": "*", "comment": "逻辑清晰。"}]}}],
            },
            "anthropic": {
                "planner": [
                    {
                        "submit": {
                            "hypotheses": [
                                {
                                    "statement": "低波动溢价显著",
                                    "rationale": "彩票偏好",
                                    "family": "volatility",
                                    "expected_sign": 1,
                                    "fields_hint": ["ret"],
                                }
                            ]
                        }
                    }
                ]
            },
        }
    }
    h = build_harness(script, panel=lowvol_panel, max_retries=0)
    snap = await h.start("测试 429 回退", target_candidates=1, max_plan_rounds=1)

    assert snap.interrupts
    assert snap.interrupts[0].value["gate"] == "holdout"
    llm_events = h.events("llm")
    assert any(
        e.payload.get("kind") == "call"
        and e.payload.get("provider") == "anthropic"
        and "deepseek:deepseek-v4-pro" in e.payload.get("fallback_from", [])
        for e in llm_events
    )
    assert "claude-opus-5" in h.accounting_store.distinct_models(h.run_id)
    assert h.accounting_store.run_spent(h.run_id) > 0.0
    h.assert_invariants()


async def test_a8_reject_holdout_a8b_reject_register_and_a8c_partial_approve(
    lowvol_panel: Any,
    two_signals_panel: Any,
) -> None:
    """A8：holdout 拒绝；A8b：register 拒绝释放 live hash；A8c：register 部分批准仅在 decide() 标未选中为 rejected。"""
    # A8：在 gate_holdout 拒绝
    script_a8 = {
        "planner": _two_hyp_planner(),
        "coder": [
            {"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}},
            {"json": {"expr": "-ts_sum(ret, 5)", "explanation": "反转"}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "需注意成本。"}]}}],
        "reporter": [{"json": compliant_report_draft("A8 拒绝 holdout 报告")}],
    }
    h1 = build_harness(script_a8, panel=lowvol_panel)
    await h1.start("测试 holdout 拒绝", target_candidates=2, max_plan_rounds=1)
    done1 = await h1.decide("holdout", "reject", selected_candidate_keys=[], reason="经济逻辑不足，换手成本过高")

    assert not done1.interrupts
    assert done1.values["holdout_trial_ids"] == []
    assert done1.values["backtest_ids"] == []
    assert "backtest" not in h1.node_path()
    assert done1.values["outcome"] == RunOutcome.holdout_declined
    assert done1.values["status"] == RunStatus.completed
    assert "经济逻辑不足，换手成本过高" in (done1.values["report_md"] or "")
    h1.assert_invariants()

    # A8b：在 gate_register 拒绝 -> 因子 rejected + factor_events(register_rejected)，释放 live hash
    h2 = build_harness(script_a8, panel=lowvol_panel)
    s2_1 = await h2.start("测试 register 拒绝", target_candidates=2, max_plan_rounds=1)
    k_lv = next(c.key for c in s2_1.values["candidates"] if c.eligible)
    await h2.decide("holdout", "approve", selected_candidate_keys=[k_lv])
    done2 = await h2.decide("register", "reject", selected_candidate_keys=[], reason="暂不入库，继续观察稳定性")

    assert not done2.interrupts
    assert done2.values["outcome"] == RunOutcome.register_declined
    assert done2.values["status"] == RunStatus.completed
    facs2 = h2.stores.factors.list_all()
    assert len(facs2) == 1
    assert facs2[0].status == "rejected"
    assert [fe.event for fe in h2.apv_service.factor_events] == ["register_rejected"]
    # 验证 live hash 已释放：同一表达式可再次 propose
    re_proposed = h2.stores.factors.propose_candidates(
        run_id="run_repropose",
        items=[(facs2[0].trial_id or 1, "lowvol_repropose", facs2[0].expr, facs2[0].canonical_hash, "重新提名")],
    )
    assert len(re_proposed) == 1

    # A8c：register 部分批准（2 候选批准 1 个）
    script_a8c = {
        "planner": [
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "低波动溢价显著存在",
                            "rationale": "彩票偏好",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        },
                        {
                            "statement": "低换手股票长期跑赢高换手",
                            "rationale": "过度交易溢价",
                            "family": "liquidity",
                            "expected_sign": 1,
                            "fields_hint": ["turnover"],
                        },
                    ]
                }
            }
        ],
        "coder": [
            {"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}},
            {"json": {"expr": "-ts_mean(turnover, 10)", "explanation": "低换手"}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "两个候选均逻辑清晰。"}]}}],
        "reporter": [{"json": compliant_report_draft("A8c 部分批准报告")}],
    }
    h3 = build_harness(script_a8c, panel=two_signals_panel)
    s3_1 = await h3.start("测试 register 部分批准", target_candidates=2, holdout_limit=2, max_plan_rounds=1)
    elig3 = [c for c in s3_1.values["candidates"] if c.eligible]
    assert len(elig3) == 2
    keys3 = [c.key for c in elig3]
    s3_2 = await h3.decide("holdout", "approve", selected_candidate_keys=keys3)
    assert s3_2.interrupts
    assert s3_2.interrupts[0].value["gate"] == "register"
    reg_apv_id = s3_2.interrupts[0].value["approval_id"]

    # 只批准第一个候选
    done3 = await h3.decide(
        "register",
        "approve",
        selected_candidate_keys=[keys3[0]],
        names={keys3[0]: "lowvol_selected"},
        reason="仅批准波动率因子入库，换手因子先观察",
    )
    assert done3.values["outcome"] == RunOutcome.registered
    by_hash_prefix = {f.canonical_hash[:12]: f for f in h3.stores.factors.list_all()}
    assert by_hash_prefix[keys3[0]].status == "approved"
    assert by_hash_prefix[keys3[1]].status == "rejected"
    # approval_items.selected 一一对应
    assert h3.apv_service.approval_items[reg_apv_id] == {keys3[0]: True, keys3[1]: False}
    # 未选中候选只有 1 条 register_rejected 事件（register resume 后不重复执行）
    rej_events = [fe for fe in h3.apv_service.factor_events if fe.event == "register_rejected"]
    assert len(rej_events) == 1
    assert rej_events[0].factor_id == by_hash_prefix[keys3[1]].factor_id


async def test_a9_crash_recovery_from_checkpoint_and_a9b_propose_idempotent(lowvol_panel: Any) -> None:
    """A9：coder 与 factor.evaluate 后崩溃重启，从 checkpoint 恢复且 ledger 无重复 trial；A9b：propose 重跑幂等。"""
    # (i) coder 处崩溃一次后恢复
    script_i = {
        "planner": [
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "低波动溢价显著",
                            "rationale": "彩票偏好",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        }
                    ]
                }
            }
        ],
        "coder": [
            {"crash_once": True, "then": {"json": {"expr": "-ts_std(ret, 20)", "explanation": "恢复后产出"}}},
        ],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "逻辑清晰。"}]}}],
        "reporter": [{"json": compliant_report_draft("A9 恢复报告")}],
    }
    h_i = build_harness(script_i, panel=lowvol_panel)
    with pytest.raises(SimulatedCrash):
        await h_i.start("测试 coder 崩溃恢复", target_candidates=1, max_plan_rounds=1)
    snap_i = await h_i.resume_after_crash()
    assert snap_i.interrupts
    assert snap_i.interrupts[0].value["gate"] == "holdout"
    assert h_i.stores.ledger.count(window="IS") == 1
    code_starts = [e for e in h_i.events("node_start") if e.node == "code"]
    assert len(code_starts) == 2
    assert code_starts[1].payload["resumed"] is True

    # (ii) factor.evaluate 写入 ledger 之后、节点返回之前崩溃 -> 重跑幂等复用 trial，不重复扣预算
    class _CrashAfterAppendGateway(InProcessGateway):
        def __init__(self) -> None:
            super().__init__(build_default_registry())
            self.crashed = False

        def call_or_raise(self, name: str, params: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
            res = super().call_or_raise(name, params, ctx)
            if name == "factor.evaluate" and not self.crashed:
                self.crashed = True
                raise SimulatedCrash("crash right after ledger.append")
            return res

    script_ii = {
        "planner": script_i["planner"],
        "coder": [{"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}}],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "逻辑清晰。"}]}}],
        "reporter": [{"json": compliant_report_draft("A9ii 恢复报告")}],
    }
    crash_gw = _CrashAfterAppendGateway()
    h_ii = build_harness(script_ii, panel=lowvol_panel, gateway_override=crash_gw)
    with pytest.raises(SimulatedCrash):
        await h_ii.start("测试 evaluate 后崩溃", target_candidates=1, max_plan_rounds=1)
    # 崩溃前 ledger 已写入 1 条 trial
    assert h_ii.stores.ledger.count(window="IS") == 1

    # 恢复后重跑 evaluate：直接复用已有 trial，ledger 仍为 1 条！
    snap_ii = await h_ii.resume_after_crash(new_gateway=InProcessGateway(build_default_registry()))
    assert snap_ii.interrupts
    assert snap_ii.interrupts[0].value["gate"] == "holdout"
    assert h_ii.stores.ledger.count(window="IS") == 1
    eval_starts = [e for e in h_ii.events("node_start") if e.node == "evaluate"]
    assert len(eval_starts) == 2
    assert eval_starts[1].payload["resumed"] is True

    # A9b：gate_register 恢复重跑时 propose 幂等，审批单仍只有 1 条且 factors 不变
    k_ii = next(c.key for c in snap_ii.values["candidates"] if c.eligible)
    await h_ii.decide("holdout", "approve", selected_candidate_keys=[k_ii])
    reg_apvs_before = [a for a in h_ii.stores.approvals.list_all() if a.gate == "register"]
    facs_before = len(h_ii.stores.factors.list_all())
    assert len(reg_apvs_before) == 1
    done_ii = await h_ii.decide("register", "approve", selected_candidate_keys=[k_ii], names={k_ii: "lowvol_recovered"})
    assert done_ii.values["outcome"] == RunOutcome.registered
    reg_apvs_after = [a for a in h_ii.stores.approvals.list_all() if a.gate == "register"]
    assert len(reg_apvs_after) == 1
    assert len(h_ii.stores.factors.list_all()) == facs_before


async def test_a10_approval_expiry_holdout_and_a10b_register(lowvol_panel: Any) -> None:
    """A10：holdout 审批过期；A10b：register 审批过期（全部候选 rejected + register_expired + 0 error）。"""
    script = {
        "planner": [
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "低波动溢价显著",
                            "rationale": "彩票偏好",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        }
                    ]
                }
            }
        ],
        "coder": [{"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}}],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "逻辑清晰。"}]}}],
        "reporter": [{"json": compliant_report_draft("A10 过期报告")}],
    }

    # A10：holdout gate 过期
    h1 = build_harness(script, panel=lowvol_panel)
    await h1.start("测试 holdout 过期", target_candidates=1, max_plan_rounds=1)
    done1 = await h1.expire("holdout")

    assert not done1.interrupts
    assert done1.values["holdout_trial_ids"] == []
    assert done1.values["outcome"] == RunOutcome.holdout_declined
    assert done1.values["status"] == RunStatus.completed
    apv1 = next(a for a in h1.stores.approvals.list_all() if a.gate == "holdout")
    assert apv1.status == "expired"
    assert apv1.decided_by == "system:expiry"
    assert apv1.reason == "审批超过 168 小时未处理，系统自动过期"
    assert "未进行 holdout（审批人拒绝或审批过期）" in (done1.values["report_md"] or "")
    assert h1.events("error") == []
    h1.assert_invariants()

    # A10b：register gate 过期
    h2 = build_harness(script, panel=lowvol_panel)
    s2 = await h2.start("测试 register 过期", target_candidates=1, max_plan_rounds=1)
    k2 = next(c.key for c in s2.values["candidates"] if c.eligible)
    await h2.decide("holdout", "approve", selected_candidate_keys=[k2])
    done2 = await h2.expire("register")

    assert not done2.interrupts
    assert done2.values["outcome"] == RunOutcome.register_declined
    assert done2.values["status"] == RunStatus.completed
    facs2 = h2.stores.factors.list_all()
    assert len(facs2) == 1
    assert facs2[0].status == "rejected"
    assert [fe.event for fe in h2.apv_service.factor_events] == ["register_expired"]
    assert any(a.action == "approval.expire" for a in h2.stores.audit.records)
    assert h2.events("error") == []
    h2.assert_invariants()

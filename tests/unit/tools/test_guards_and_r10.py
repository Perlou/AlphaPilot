"""护栏 G1–G6、R10 AST 语义扫描、HOLDOUT 前置校验与脱敏测试（testing-and-evals.md §3.6）。"""

from __future__ import annotations

import ast
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from alphapilot.core.clock import FrozenClock
from alphapilot.core.ids import new_id
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.quant.dsl.canonical import canonical_hash
from alphapilot.quant.research.splits import SampleSplit, qtc09_split
from alphapilot.tools import (
    Actor,
    ApprovalForbidden,
    ApprovalRecord,
    BudgetExceeded,
    BudgetView,
    DataCutoffViolation,
    HoldoutViolation,
    InMemorySessionLimiter,
    InMemoryStores,
    InProcessGateway,
    RateLimitExceeded,
    RedactionViolation,
    ToolContext,
    ToolErrorCode,
    ToolMeta,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    build_default_registry,
    canonical_to_wire,
    enforce_resource_limits,
    redact,
    sanitize_text,
)


def _approve_in_test(
    stores: InMemoryStores,
    approval_id: str,
    *,
    selected_keys: tuple[str, ...],
    names: dict[str, str] | None = None,
) -> ApprovalRecord:
    """测试专用审批写入辅助函数（位于 tests/，不出现在 src/tools|agents|mcp 中，遵守 R10）。"""
    cur = stores.approvals.get(approval_id)
    assert cur is not None
    updated = ApprovalRecord(
        approval_id=cur.approval_id,
        run_id=cur.run_id,
        gate=cur.gate,
        round=cur.round,
        status="approved",
        payload=cur.payload,
        selected_candidate_keys=selected_keys,
        names=dict(names) if names else {},
        decided_by=new_id("usr"),
        reason="测试审批通过",
        created_at=cur.created_at,
    )
    stores.approvals._by_id[approval_id] = updated
    return updated


@pytest.fixture(scope="module")
def small_panel() -> Any:
    return synthetic_panel(n=40, seed=7)


def _make_ctx(
    panel: Any,
    stores: InMemoryStores,
    *,
    profile: Any = "research",
    actor_kind: Any = "agent",
    run_id: str | None = None,
    snapshot_id: str | None = None,
    split: SampleSplit | None = None,
    api_key_id: str | None = None,
    strict_cutoff: bool = False,
    strict_redaction: bool = False,
    holdout_limit: int = 5,
    session_id: str | None = None,
) -> ToolContext:
    rid = run_id or new_id("run")
    snap_id = snapshot_id or panel.snapshot_id or "snap_test_01"
    eff_split = split or qtc09_split(data_end=panel.dates[-1].date())
    services = stores.build_services(panel, known_biases=["测试偏差：数据截至 2024-12-31，含 600519.SH"])
    used, limit = stores.ledger.run_usage(rid)
    return ToolContext(
        run_id=rid,
        actor=Actor(kind=actor_kind, id=f"{actor_kind}:tester", roles=frozenset({"researcher"}), api_key_id=api_key_id),
        profile=profile,
        snapshot_id=snap_id,
        split=eff_split,
        budget=BudgetView(trials_max=limit, trials_used=used),
        ledger=stores.ledger,
        clock=stores.clock,
        services=services,
        strict_cutoff=strict_cutoff,
        strict_redaction=strict_redaction,
        holdout_limit=holdout_limit,
        session_id=session_id,
    )


def test_r10_ast_no_decide_calls_in_tools_agents_mcp() -> None:
    """R10 语义规则：AST 扫描 tools/、agents/、mcp/，绝不允许出现对 decide 的调用或定义。"""
    src_root = Path(__file__).resolve().parents[3] / "src" / "alphapilot"
    violations: list[str] = []
    for sub in ("tools", "agents", "mcp"):
        sub_dir = src_root / sub
        if not sub_dir.exists():
            continue
        for py in sorted(sub_dir.rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Attribute) and func.attr == "decide":
                        violations.append(f"{py}:{node.lineno} 调用 .decide()")
                    elif isinstance(func, ast.Name) and func.id == "decide":
                        violations.append(f"{py}:{node.lineno} 调用 decide()")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "decide":
                    violations.append(f"{py}:{node.lineno} 定义 decide()")
    assert violations == [], f"违反 R10 护栏：{violations}"


def test_g1_data_cutoff_and_snapshot_mismatch(small_panel: Any) -> None:
    clock = FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC))
    stores = InMemoryStores(clock=clock)
    panel_tagged = small_panel
    panel_tagged.snapshot_id = "snap_real_1"

    ctx = _make_ctx(panel_tagged, stores, snapshot_id="snap_real_1")
    view = ctx.services.data_view_factory(ctx, None)
    assert view.panel_is.dates.max().date() <= ctx.split.is_end
    assert view.signal_dates.max().date() < ctx.split.is_end
    assert view.truncated is False

    # 请求超过 is_end：默认截断并标记 truncated=True
    view_trunc = ctx.services.data_view_factory(ctx, date(2024, 6, 1))
    assert view_trunc.truncated is True
    assert view_trunc.panel_is.dates.max().date() <= ctx.split.is_end

    # strict 模式抛 DataCutoffViolation
    ctx_strict = _make_ctx(panel_tagged, stores, snapshot_id="snap_real_1", strict_cutoff=True)
    with pytest.raises(DataCutoffViolation) as exc_info:
        ctx_strict.services.data_view_factory(ctx_strict, date(2024, 6, 1))
    assert exc_info.value.code == ToolErrorCode.DATA_CUTOFF

    # snapshot_id 不一致抛 E_SNAPSHOT_MISMATCH
    ctx_bad = _make_ctx(panel_tagged, stores, snapshot_id="snap_other")
    gw = InProcessGateway(build_default_registry())
    res = gw.call("data.describe", {}, ctx_bad)
    assert res.ok is False
    assert res.error is not None
    assert res.error.code == ToolErrorCode.SNAPSHOT_MISMATCH


def test_g2_budget_three_tiers_and_post_gate(small_panel: Any) -> None:
    clock = FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC))
    stores = InMemoryStores(clock=clock, default_run_max_trials=2, daily_trial_cap=4, api_key_daily_cap=3)
    gw = InProcessGateway(build_default_registry())

    ctx1 = _make_ctx(small_panel, stores, run_id="run_1", api_key_id="k1")
    # 1. 非法 DSL 不消耗预算
    bad = gw.call("factor.evaluate", {"expr": "eval('1')"}, ctx1)
    assert bad.ok is False
    assert bad.error is not None
    assert bad.error.code == ToolErrorCode.DSL_INVALID
    assert stores.ledger.run_usage("run_1")[0] == 0

    # 2. 消耗 2 次 run 预算后，第 3 次触发 E_BUDGET_TRIALS
    assert gw.call("factor.evaluate", {"expr": "-ts_std(ret, 20)"}, ctx1).ok is True
    assert gw.call("factor.evaluate", {"expr": "-ts_sum(ret, 5)"}, ctx1).ok is True
    over_run = gw.call("factor.evaluate", {"expr": "-ts_std(ret, 10)"}, ctx1)
    assert over_run.ok is False
    assert over_run.error is not None
    assert over_run.error.code == ToolErrorCode.BUDGET_TRIALS
    with pytest.raises(BudgetExceeded):
        gw.call_or_raise("factor.evaluate", {"expr": "-ts_std(ret, 10)"}, ctx1)

    # 3. 同一 API key 开新 run：第 3 次成功，第 4 次触发 E_BUDGET_KEY
    ctx2 = _make_ctx(small_panel, stores, run_id="run_2", api_key_id="k1")
    assert gw.call("factor.evaluate", {"expr": "-ts_std(ret, 10)"}, ctx2).ok is True
    over_key = gw.call("factor.evaluate", {"expr": "-ts_std(ret, 15)"}, ctx2)
    assert over_key.ok is False
    assert over_key.error is not None
    assert over_key.error.code == ToolErrorCode.BUDGET_KEY

    # 4. 换 API key：post_gate 池绕过 run.max_trials，但仍受项目日上限 (4) 约束
    res_pg = stores.ledger.reserve("run_1", 1, pool="post_gate")
    stores.ledger.release(res_pg)
    ctx3 = _make_ctx(small_panel, stores, run_id="run_3", api_key_id="k2")
    assert gw.call("factor.evaluate", {"expr": "-ts_std(ret, 15)"}, ctx3).ok is True
    over_day = gw.call("factor.evaluate", {"expr": "-ts_std(ret, 25)"}, ctx3)
    assert over_day.ok is False
    assert over_day.error is not None
    assert over_day.error.code == ToolErrorCode.BUDGET_DAILY


def test_g3_holdout_guards_and_backtest_precondition(small_panel: Any) -> None:  # noqa: PLR0915
    clock = FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC))
    stores = InMemoryStores(clock=clock, default_run_max_trials=20)
    gw = InProcessGateway(build_default_registry())

    ctx_res = _make_ctx(small_panel, stores, run_id="run_a", profile="research")
    r1 = gw.call_or_raise("factor.evaluate", {"expr": "-ts_std(ret, 20)"}, ctx_res)
    r2 = gw.call_or_raise("factor.evaluate", {"expr": "-ts_std(ret, 21)"}, ctx_res)
    r3 = gw.call_or_raise("factor.evaluate", {"expr": "-ts_sum(ret, 5)"}, ctx_res)
    assert r1.data is not None
    assert r2.data is not None
    assert r3.data is not None
    h1 = r1.data["canonical_hash"]
    h2 = r2.data["canonical_hash"]
    h3 = r3.data["canonical_hash"]
    tid1 = int(r1.data["trial_id"])

    # research profile 不能调 holdout.evaluate
    res_forbid = gw.call("holdout.evaluate", {"approval_id": "apv_x", "canonical_hash": h1}, ctx_res)
    assert res_forbid.ok is False
    assert res_forbid.error is not None
    assert res_forbid.error.code == ToolErrorCode.PROFILE_FORBIDDEN
    assert any(e.event_type == "guardrail" for e in stores.events.records)
    assert any(a.action == "guardrail.block" for a in stores.audit.records)

    # internal profile：未批准审批 -> E_HOLDOUT_NO_APPROVAL
    ctx_int = _make_ctx(small_panel, stores, run_id="run_a", profile="internal", holdout_limit=1)
    apv = stores.approvals.ensure_pending(run_id="run_a", gate="holdout", round=0, payload={})
    with pytest.raises(HoldoutViolation) as e_no:
        gw.call_or_raise("holdout.evaluate", {"approval_id": apv.approval_id, "canonical_hash": h1}, ctx_int)
    assert e_no.value.code == ToolErrorCode.HOLDOUT_NO_APPROVAL

    # 批准但只选中 h1 与 h2（未选 h3）
    _approve_in_test(stores, apv.approval_id, selected_keys=(h1[:12], h2[:12]))
    with pytest.raises(HoldoutViolation) as e_sel:
        gw.call_or_raise("holdout.evaluate", {"approval_id": apv.approval_id, "canonical_hash": h3}, ctx_int)
    assert e_sel.value.code == ToolErrorCode.HOLDOUT_NOT_SELECTED

    # HOLDOUT 回测缺少 approval_id -> 抛 HoldoutViolation 并记录 guardrail.block 审计日志
    audit_before = len(stores.audit.records)
    with pytest.raises(HoldoutViolation) as e_no_apv_bt:
        gw.call_or_raise(
            "backtest.run",
            {"trial_id": tid1, "window": "HOLDOUT", "method": "topn", "top_n": 15},
            ctx_int,
        )
    assert e_no_apv_bt.value.code == ToolErrorCode.HOLDOUT_NO_APPROVAL
    assert len(stores.audit.records) == audit_before + 1
    assert stores.audit.records[-1].action == "guardrail.block"

    # G3 规则 6：未做 holdout.evaluate 前请求 HOLDOUT 回测 -> E_HOLDOUT_NOT_EVALUATED（不写 trial 不扣预算）
    before_wm = stores.ledger.watermark()
    with pytest.raises(HoldoutViolation) as e_pre:
        gw.call_or_raise(
            "backtest.run",
            {"trial_id": tid1, "window": "HOLDOUT", "approval_id": apv.approval_id, "method": "topn", "top_n": 15},
            ctx_int,
        )
    assert e_pre.value.code == ToolErrorCode.HOLDOUT_NOT_EVALUATED
    assert stores.ledger.watermark() == before_wm

    # 正常执行 holdout.evaluate
    ho1 = gw.call_or_raise("holdout.evaluate", {"approval_id": apv.approval_id, "canonical_hash": h1}, ctx_int)
    assert ho1.data is not None
    assert ho1.data["window"] == "HOLDOUT"
    assert ho1.data["evidence_level"] == "PSEUDO_OOS"

    # 完成 holdout.evaluate 后，同一窗口 HOLDOUT 回测通过且幂等
    bt_ho = gw.call_or_raise(
        "backtest.run",
        {"trial_id": tid1, "window": "HOLDOUT", "approval_id": apv.approval_id, "method": "topn", "top_n": 15},
        ctx_int,
    )
    assert bt_ho.data is not None
    assert bt_ho.data["window"] == "HOLDOUT"
    bt_ho_again = gw.call_or_raise(
        "backtest.run",
        {"trial_id": tid1, "window": "HOLDOUT", "approval_id": apv.approval_id, "method": "topn", "top_n": 15},
        ctx_int,
    )
    assert bt_ho_again.data is not None
    assert bt_ho_again.data["backtest_id"] == bt_ho.data["backtest_id"]

    # 超出 holdout_limit=1 -> E_HOLDOUT_LIMIT
    with pytest.raises(HoldoutViolation) as e_lim:
        gw.call_or_raise("holdout.evaluate", {"approval_id": apv.approval_id, "canonical_hash": h2}, ctx_int)
    assert e_lim.value.code == ToolErrorCode.HOLDOUT_LIMIT

    # 新 run 对同一 canonical_hash（同 holdout_window_id）-> E_HOLDOUT_REUSED
    ctx_int_b = _make_ctx(small_panel, stores, run_id="run_b", profile="internal", holdout_limit=5)
    apv_b = stores.approvals.ensure_pending(run_id="run_b", gate="holdout", round=0, payload={})
    _approve_in_test(stores, apv_b.approval_id, selected_keys=(h1[:12], h2[:12]))
    with pytest.raises(HoldoutViolation) as e_reused:
        gw.call_or_raise("holdout.evaluate", {"approval_id": apv_b.approval_id, "canonical_hash": h1}, ctx_int_b)
    assert e_reused.value.code == ToolErrorCode.HOLDOUT_REUSED

    # 新 run 对高相关表达式 -ts_std(ret, 21)（与 -ts_std(ret, 20) IS 相关 > 0.95）-> E_HOLDOUT_REUSED_CORR
    with pytest.raises(HoldoutViolation) as e_corr:
        gw.call_or_raise("holdout.evaluate", {"approval_id": apv_b.approval_id, "canonical_hash": h2}, ctx_int_b)
    assert e_corr.value.code == ToolErrorCode.HOLDOUT_REUSED_CORR

    # 换一个不同 holdout_window_id 的 split 版本，先前窗口的 holdout.evaluate 不算数 -> E_HOLDOUT_NOT_EVALUATED
    other_split = SampleSplit(
        split_id="alt_split",
        is_start=date(2019, 1, 2),
        is_end=date(2022, 6, 30),
        embargo_days=5,
        holdout_start=date(2022, 7, 10),
        holdout_end=date(2024, 6, 30),
        data_end=date(2024, 12, 31),
    )
    ctx_other_split = _make_ctx(small_panel, stores, run_id="run_b", profile="internal", split=other_split)
    with pytest.raises(HoldoutViolation) as e_other:
        gw.call_or_raise(
            "backtest.run",
            {"trial_id": tid1, "window": "HOLDOUT", "approval_id": apv_b.approval_id, "method": "topn", "top_n": 15},
            ctx_other_split,
        )
    assert e_other.value.code == ToolErrorCode.HOLDOUT_NOT_EVALUATED


def test_g4_approval_forbidden_and_g5_redaction_and_g6_limits(small_panel: Any) -> None:  # noqa: PLR0915
    clock = FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC))
    stores = InMemoryStores(clock=clock)
    assert not hasattr(stores.approvals, "decide")

    # G5：research profile 脱敏日期、A 股+北交所代码、DENY_KEYS 与失败路径
    ctx_res = _make_ctx(small_panel, stores, profile="research")
    raw_res = ToolResult(
        ok=True,
        data={
            "note": "样本 2024-06-28、20240628、2024年6月，股票 600519.SH、000001、920001.BJ",
            "holdout_ic": 0.05,
            "ho_p": 0.01,
            "rows": [{"window": "HOLDOUT", "x": 1}, {"window": "IS", "x": 2}],
        },
        warnings=["警告 2024-05-01 股票 830799"],
        meta=ToolMeta(tool="demo.tool"),
    )
    red = redact(raw_res, ctx_res, free_text_fields=frozenset({"note"}))
    assert red.data is not None
    assert "2024" not in red.data["note"]
    assert "600519" not in red.data["note"]
    assert "920001" not in red.data["note"]
    assert "holdout_ic" not in red.data
    assert "ho_p" not in red.data
    assert len(red.data["rows"]) == 1
    assert red.data["rows"][0]["window"] == "IS"
    assert "[date]" in red.warnings[0]
    assert "[code]" in red.warnings[0]
    assert red.meta.redactions >= 7

    # strict_redaction=True 在非自由文本字段命中时抛 RedactionViolation
    ctx_strict = _make_ctx(small_panel, stores, profile="research", strict_redaction=True)
    bad_struct = ToolResult(ok=True, data={"title": "600519.SH 报告"}, meta=ToolMeta(tool="demo.tool"))
    with pytest.raises(RedactionViolation):
        redact(bad_struct, ctx_strict)

    # ops profile 保留 FORWARD 日期与股票代码
    ctx_ops = _make_ctx(small_panel, stores, profile="ops")
    ops_res = ToolResult(
        ok=True,
        data={"as_of": "2025-03-01", "symbol": "600519.SH"},
        meta=ToolMeta(tool="trade.state"),
    )
    red_ops = redact(ops_res, ctx_ops)
    assert red_ops.data == {"as_of": "2025-03-01", "symbol": "600519.SH"}
    assert red_ops.meta.redactions == 0

    # G6：列表截断、文本截断、会话限流与超时
    big = ToolResult(ok=True, data={"items": list(range(50)), "txt": "x" * 1000}, meta=ToolMeta(tool="demo.tool"))
    lim = enforce_resource_limits(big, max_items=10, max_text_bytes=128)
    assert lim.meta.truncated is True
    assert lim.data is not None
    assert len(lim.data["items"]) == 10
    assert len(lim.data["txt"]) == 128

    limiter = InMemorySessionLimiter(max_per_minute=2, max_concurrent_trials=1)
    rel1 = limiter.acquire(session_id="s1", counts_trial=True)
    with pytest.raises(RateLimitExceeded):
        limiter.acquire(session_id="s1", counts_trial=True)
    rel1()
    limiter.acquire(session_id="s1", counts_trial=False)()
    with pytest.raises(RateLimitExceeded):
        limiter.acquire(session_id="s1", counts_trial=False)

    # 文本净化（防 prompt injection）
    assert sanitize_text("hello <script>x</script> [click](https://evil.com)\x00") == "hello x click"

    # 工具超时返回 E_TIMEOUT
    class _EmptyIn(BaseModel):
        model_config = ConfigDict(extra="forbid")

    class _EmptyOut(BaseModel):
        model_config = ConfigDict(extra="forbid")

    def _slow(_ctx: ToolContext, _p: _EmptyIn) -> ToolResult:
        time.sleep(0.3)
        return ToolResult(ok=True, data={}, meta=ToolMeta(tool="demo.slow"))

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="demo.slow",
            wire_name=canonical_to_wire("demo.slow"),
            description="slow",
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=_EmptyIn,
            output_model=_EmptyOut,
            fn=_slow,
            timeout_s=0.05,
        )
    )
    gw_slow = InProcessGateway(reg)
    res_to = gw_slow.call("demo.slow", {}, ctx_res)
    assert res_to.ok is False
    assert res_to.error is not None
    assert res_to.error.code == ToolErrorCode.TIMEOUT

    # G4：registry.register 拒绝 pending 审批
    gw = InProcessGateway(build_default_registry())
    ctx_int = _make_ctx(small_panel, stores, run_id="run_reg", profile="internal")
    apv_reg = stores.approvals.ensure_pending(run_id="run_reg", gate="register", round=0, payload={})
    with pytest.raises(ApprovalForbidden):
        gw.call_or_raise("registry.register", {"approval_id": apv_reg.approval_id}, ctx_int)

    # 确认 canonical_hash 导入有效（供后续扩展）
    assert len(canonical_hash("-ts_std(ret, 20)")) >= 12

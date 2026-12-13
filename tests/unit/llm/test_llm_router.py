"""LLM Router、官方 SDK HTTP 层（respx / httpx2）、计价、缓存与回退单元测试。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
import respx

from alphapilot.core.clock import FrozenClock
from alphapilot.core.errors import ConfigError
from alphapilot.llm import (
    Accounting,
    AnthropicProvider,
    CallCtx,
    ChatRequest,
    DeepSeekProvider,
    DraftOut,
    FakeProvider,
    FakeScript,
    FileCacheBackend,
    InMemoryAccountingStore,
    InMemoryCacheBackend,
    LLMBadRequest,
    LLMBudgetExceeded,
    LLMCache,
    LLMCacheMiss,
    LLMRouter,
    LLMToolSpec,
    Message,
    ModelRef,
    PlanOutput,
    ReasoningTrace,
    ThinkingCfg,
    ToolCall,
    Usage,
    cache_key,
    collapse_history,
    cost_usd,
    is_peak,
    load_llm_config,
    to_strict_schema,
)


def _load_test_cfg() -> Any:
    return load_llm_config(Path("configs/llm.yaml"), filter_missing_keys=False, offline=False)


class _FakeHolidayCal:
    def __init__(self, holidays: set[date]) -> None:
        self.holidays = holidays

    def is_cn_holiday(self, day: date) -> bool | None:
        return day in self.holidays


def test_config_rejects_forbidden_models_and_rewrites_alias() -> None:
    cfg = _load_test_cfg()
    assert cfg.resolve_model_id("deepseek-v4-flash") == "deepseek-flash"
    with pytest.raises(ConfigError):
        cfg.resolve_model_id("deepseek-chat")
    with pytest.raises(ConfigError):
        cfg.resolve_model_id("deepseek-reasoner")

    bad_raw = cfg.model_dump()
    bad_raw["roles"]["coder"]["chain"] = ["deepseek:deepseek-chat"]
    with pytest.raises(ConfigError):
        load_llm_config(bad_raw, filter_missing_keys=False, offline=False)


def test_deepseek_peak_pricing_utc_boundaries_and_holidays() -> None:
    cfg = _load_test_cfg()
    scheme = cfg.pricing_schemes["deepseek_peak"]
    m_pro = cfg.models["deepseek-v4-pro"]

    # 周三 UTC 02:30 -> 高峰（01:00–04:00）
    t_peak = datetime(2026, 11, 4, 2, 30, tzinfo=UTC)
    assert is_peak(t_peak, scheme) is True
    # 周三 UTC 04:00（结束时间不含）-> 非高峰
    t_off = datetime(2026, 11, 4, 4, 0, tzinfo=UTC)
    assert is_peak(t_off, scheme) is False
    # 周三 UTC 07:00 -> 高峰（06:00–10:00）
    t_peak2 = datetime(2026, 11, 4, 7, 0, tzinfo=UTC)
    assert is_peak(t_peak2, scheme) is True
    # 周六 UTC 02:30 -> 非高峰
    t_sat = datetime(2026, 11, 7, 2, 30, tzinfo=UTC)
    assert is_peak(t_sat, scheme) is False
    # 法定节假日全天非高峰
    cal = _FakeHolidayCal({date(2026, 10, 1)})
    t_hol = datetime(2026, 10, 1, 2, 30, tzinfo=UTC)
    assert is_peak(t_hol, scheme, calendar=cal) is False

    u = Usage(input_cache_hit=1_000_000, input_cache_miss=1_000_000, output=1_000_000, reasoning=500_000)
    # 计费时 reasoning 不重复计算（output 已包含 reasoning）
    c_peak, flag_peak = cost_usd(m_pro, u, t_peak, t_peak, schemes=cfg.pricing_schemes)
    c_off, flag_off = cost_usd(m_pro, u, t_off, t_off, schemes=cfg.pricing_schemes)
    assert flag_peak is True
    assert flag_off is False
    assert c_peak == pytest.approx(0.044 + 1.32 + 3.96)
    assert c_off == pytest.approx(0.022 + 0.66 + 1.98)

    # 跨边界 straddle_policy=peak_if_any：开始非高峰、结束高峰 -> 按高峰计价
    c_straddle, flag_straddle = cost_usd(m_pro, u, t_off, t_peak2, schemes=cfg.pricing_schemes)
    assert flag_straddle is True
    assert c_straddle == c_peak


@respx.mock
async def test_deepseek_provider_thinking_no_temp_and_reasoning_roundtrip() -> None:
    captured_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-ds-1",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "DeepSeek-V4-Pro-0813",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '{"expr": "-ts_std(ret, 20)", "explanation": "低波动"}',
                            "reasoning_content": "先检查波动率逻辑",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1200,
                    "prompt_cache_hit_tokens": 200,
                    "prompt_cache_miss_tokens": 1000,
                    "completion_tokens": 300,
                    "completion_tokens_details": {"reasoning_tokens": 150},
                },
            },
        )

    respx.post("https://api.deepseek.com/chat/completions").mock(side_effect=_handler)
    respx.post("https://api.deepseek.com/beta/chat/completions").mock(side_effect=_handler)

    cfg = _load_test_cfg()
    ds = DeepSeekProvider(cfg.providers["deepseek"], api_key="sk-test-fake")

    # 1. thinking=enabled：显式发 thinking.type=enabled 与 reasoning_effort，绝不发 temperature
    req1 = ChatRequest(
        model="deepseek-v4-pro",
        messages=[
            Message(role="system", content="请只输出 json"),
            Message(role="user", content="写一个低波动因子"),
        ],
        mode="json_object",
        thinking=ThinkingCfg(enabled=True, effort="high"),
        temperature=0.5,
        max_tokens=2048,
    )
    resp1 = await ds.chat(req1)
    assert resp1.reasoning is not None
    assert resp1.reasoning.text == "先检查波动率逻辑"
    assert resp1.usage.input_cache_hit == 200
    assert resp1.usage.input_cache_miss == 1000
    assert resp1.usage.reasoning == 150
    assert "temperature" not in captured_bodies[0]
    assert captured_bodies[0]["thinking"] == {"type": "enabled"}
    assert captured_bodies[0]["reasoning_effort"] == "high"
    assert captured_bodies[0]["response_format"] == {"type": "json_object"}

    # 2. thinking=enabled + tools：必须回传历史 assistant 的 reasoning_content
    req2 = ChatRequest(
        model="deepseek-v4-pro",
        messages=[
            Message(role="system", content="研究助手"),
            Message(role="user", content="查字段"),
            Message(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="c1", name="data_describe", arguments={})],
                reasoning=ReasoningTrace(provider="deepseek", model="deepseek-v4-pro", text="我先调用 data_describe"),
            ),
            Message(role="tool", tool_call_id="c1", content='{"ok":true}'),
        ],
        tools=[
            LLMToolSpec(
                wire_name="data_describe",
                description="描述字段",
                input_schema={"type": "object", "properties": {}},
            )
        ],
        thinking=ThinkingCfg(enabled=True, effort="high"),
        max_tokens=2048,
    )
    await ds.chat(req2)
    sent_asst = next(m for m in captured_bodies[1]["messages"] if m["role"] == "assistant")
    assert sent_asst["reasoning_content"] == "我先调用 data_describe"

    # 3. strict_tool 走 /beta 且所有 function 均为 strict: true
    req3 = ChatRequest(
        model="deepseek-v4-pro",
        messages=[Message(role="user", content="输出")],
        mode="strict_tool",
        schema_model=DraftOut,
        thinking=ThinkingCfg(enabled=False),
        temperature=0.0,
        max_tokens=1024,
    )
    await ds.chat(req3)
    assert captured_bodies[2]["temperature"] == 0.0
    assert captured_bodies[2]["tools"][0]["function"]["strict"] is True
    assert captured_bodies[2]["tools"][0]["function"]["parameters"]["additionalProperties"] is False


async def test_anthropic_provider_never_sends_temperature_and_preserves_thinking() -> None:
    captured: list[dict[str, Any]] = []

    def _mock_handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        return httpx2.Response(
            200,
            json={
                "id": "msg_test_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5",
                "content": [
                    {"type": "thinking", "thinking": "分析中", "signature": "sig_abc"},
                    {"type": "text", "text": '{"expr": "-ts_std(ret, 20)", "explanation": "低波动"}'},
                ],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 500, "output_tokens": 120, "cache_read_input_tokens": 50},
            },
        )

    transport = httpx2.MockTransport(_mock_handler)
    client = httpx2.AsyncClient(transport=transport, trust_env=False)
    cfg = _load_test_cfg()
    prov = AnthropicProvider(cfg.providers["anthropic"], models=cfg.models, api_key="sk-ant-fake", http_client=client)

    req = ChatRequest(
        model="claude-opus-5",
        messages=[
            Message(role="system", content="系统提示"),
            Message(role="user", content="写因子"),
        ],
        mode="text",
        thinking=ThinkingCfg(enabled=True, effort="high"),
        temperature=0.7,
        max_tokens=4096,
    )
    resp = await prov.chat(req)
    assert "temperature" not in captured[0]
    assert "top_p" not in captured[0]
    assert "top_k" not in captured[0]
    assert captured[0]["thinking"] == {"type": "adaptive"}
    assert captured[0]["output_config"]["effort"] == "high"
    assert resp.reasoning is not None
    assert resp.reasoning.blocks is not None
    assert resp.reasoning.blocks[0]["signature"] == "sig_abc"


async def test_router_cache_key_stability_file_cache_and_readonly_miss(tmp_path: Path) -> None:
    cfg = _load_test_cfg()
    req = ChatRequest(
        model="deepseek-flash",
        messages=[Message(role="system", content="sys"), Message(role="user", content="hello")],
        mode="json_object",
        schema_model=DraftOut,
        thinking=ThinkingCfg(enabled=False),
        temperature=0.0,
        max_tokens=1024,
    )
    ref = ModelRef(provider="deepseek", model="deepseek-flash")
    k1 = cache_key(ref, req, "v1")
    k2 = cache_key(ref, req.model_copy(update={"step": 9, "attempt": 2}), "v1")
    k3 = cache_key(ref, req, "v2")
    assert k1 == k2
    assert k1 != k3

    # 1. readonly 缓存未命中抛 LLMCacheMiss 且不发请求
    script = FakeScript({"coder": [{"json": {"expr": "-ts_std(ret, 20)", "explanation": "ok"}}]})
    fake_ds = FakeProvider(script=script, name="deepseek")
    router_ro = LLMRouter(
        cfg,
        {"deepseek": fake_ds},
        cache=LLMCache(mode="readonly", backend=InMemoryCacheBackend()),
        clock=FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC)),
    )
    with pytest.raises(LLMCacheMiss):
        await router_ro.complete_structured(
            "coder",
            [Message(role="user", content="写低波动因子")],
            DraftOut,
            ctx=CallCtx(run_id="r1", node="code", role="coder"),
        )
    assert len(fake_ds.requests) == 0

    # 2. readwrite 写入 FileCacheBackend 后，第二次命中缓存（0 次额外调用，cost=0）
    fbackend = FileCacheBackend(tmp_path / "llm_cache")
    router_rw = LLMRouter(
        cfg,
        {"deepseek": fake_ds},
        cache=LLMCache(mode="readwrite", backend=fbackend),
        clock=FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC)),
    )
    obj1, meta1 = await router_rw.complete_structured(
        "coder",
        [Message(role="user", content="写低波动因子")],
        DraftOut,
        ctx=CallCtx(run_id="r1", node="code", role="coder"),
    )
    assert obj1.expr == "-ts_std(ret, 20)"
    assert meta1.cache_hit is False
    # json_object 模式自动注入含 "json" 的 schema block
    assert "json" in (fake_ds.requests[0].request.messages[0].content or "").lower()

    obj2, meta2 = await router_rw.complete_structured(
        "coder",
        [Message(role="user", content="写低波动因子")],
        DraftOut,
        ctx=CallCtx(run_id="r2", node="code", role="coder"),
    )
    assert obj2 == obj1
    assert meta2.cache_hit is True
    assert meta2.cost_usd == 0.0
    assert len(fake_ds.requests) == 1


async def test_router_blank_retry_repair_fallback_bad_request_and_budget() -> None:
    cfg = _load_test_cfg()
    # 设 max_retries=0 让 429 快速验证回退
    cfg.providers["deepseek"].max_retries = 0
    store = InMemoryAccountingStore()
    clock = FrozenClock(datetime(2026, 11, 4, 2, 0, tzinfo=UTC))

    # A. 空白重试 + 修复重试
    script_retry = FakeScript(
        {
            "coder": [
                {"blank": True},
                {"raw": '```json\n{"expr": '},  # 截断 JSON -> 修复重试
                {"json": {"expr": "-ts_std(ret, 20)", "explanation": "已修复"}},
            ]
        }
    )
    fake_ds = FakeProvider(script=script_retry, name="deepseek")
    router = LLMRouter(
        cfg,
        {"deepseek": fake_ds},
        cache=LLMCache(mode="off"),
        accounting=Accounting(budget=cfg.budget, store=store, clock=clock),
        clock=clock,
    )
    out, meta = await router.complete_structured(
        "coder",
        [Message(role="user", content="写因子")],
        DraftOut,
        ctx=CallCtx(run_id="r_retry", node="code", role="coder"),
    )
    assert out.expr == "-ts_std(ret, 20)"
    assert meta.attempts == 3
    outcomes = [c.outcome for c in store.list_calls("r_retry")]
    assert outcomes == ["empty", "invalid", "repaired"]

    # B. 429 触发回退到 anthropic，且 400 不回退直接抛 LLMBadRequest
    script_fb = FakeScript(
        {
            "providers": {
                "deepseek": {"planner": [{"error": "rate_limit"}, {"error": "bad_request"}]},
                "anthropic": {
                    "planner": [
                        {
                            "json": {
                                "hypotheses": [
                                    {
                                        "statement": "低波动股票收益更稳健",
                                        "rationale": "散户偏好高波动导致过热",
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
    )
    router_fb = LLMRouter(
        cfg,
        {
            "deepseek": FakeProvider(script=script_fb, name="deepseek"),
            "anthropic": FakeProvider(script=script_fb, name="anthropic"),
        },
        cache=LLMCache(mode="off"),
        clock=clock,
    )
    plan_out, plan_meta = await router_fb.complete_structured(
        "planner",
        [Message(role="user", content="提出假设")],
        PlanOutput,
        ctx=CallCtx(run_id="r_fb", node="plan", role="planner"),
    )
    assert plan_meta.provider == "anthropic"
    assert plan_meta.fallback_from == ["deepseek:deepseek-v4-pro"]
    assert len(plan_out.hypotheses) == 1

    with pytest.raises(LLMBadRequest):
        await router_fb.complete_structured(
            "planner",
            [Message(role="user", content="400 不回退")],
            PlanOutput,
            ctx=CallCtx(run_id="r_fb", node="plan", role="planner"),
        )

    # C. 预算不足抛 LLMBudgetExceeded（不回退），report 池可使用预留额度
    tiny_budget = cfg.budget.model_copy(update={"run_usd": 0.05, "report_reserve_usd": 0.05})
    router_bud = LLMRouter(
        cfg,
        {"deepseek": FakeProvider(script=FakeScript({"planner": [{"json": {}}]}), name="deepseek")},
        cache=LLMCache(mode="off"),
        accounting=Accounting(budget=tiny_budget, clock=clock),
        clock=clock,
    )
    with pytest.raises(LLMBudgetExceeded):
        await router_bud.complete_structured(
            "planner",
            [Message(role="user", content="超预算")],
            PlanOutput,
            ctx=CallCtx(run_id="r_bud", node="plan", role="planner", reserve_pool="normal"),
        )


async def test_run_tool_loop_deepseek_sim_and_cross_model_collapse() -> None:
    cfg = _load_test_cfg()
    cfg.providers["deepseek"].max_retries = 0
    clock = FrozenClock(datetime(2026, 11, 8, 8, 0, tzinfo=UTC))

    # 1. DeepSeek 正常多轮 tool loop（sim="deepseek" 验证每轮完整回传 reasoning_content）
    script = FakeScript(
        {
            "sim": "deepseek",
            "providers": {
                "deepseek": {
                    "planner": [
                        {"tool_calls": [{"name": "data_describe", "args": {}}], "reasoning": "先查字段"},
                        {"error": "rate_limit"},  # 第 2 轮触发回退到 anthropic -> 必须折叠历史！
                    ]
                },
                "anthropic": {
                    "planner": [
                        {
                            "submit": {
                                "hypotheses": [
                                    {
                                        "statement": "低波动溢价显著存在",
                                        "rationale": "高波动受散户追捧导致未来收益偏弱",
                                        "family": "volatility",
                                        "expected_sign": 1,
                                        "fields_hint": ["ret"],
                                    }
                                ],
                                "notes": "回退完成",
                            }
                        }
                    ]
                },
            },
        }
    )
    ant = FakeProvider(script=script, name="anthropic")
    router = LLMRouter(
        cfg,
        {"deepseek": FakeProvider(script=script, name="deepseek", sim="deepseek"), "anthropic": ant},
        cache=LLMCache(mode="off"),
        clock=clock,
    )
    tools = [
        LLMToolSpec(
            wire_name="data_describe",
            description="描述字段",
            input_schema={"type": "object", "properties": {}},
        )
    ]
    res = await router.run_tool_loop(
        "planner",
        [Message(role="system", content="系统"), Message(role="user", content="目标：找低波动因子")],
        tools,
        max_steps=6,
        executor=lambda name, _args: {"ok": True, "data": {"fields": ["ret"], "tool": name}},
        final_schema=PlanOutput,
        ctx=CallCtx(run_id="r_loop", node="plan", role="planner"),
    )
    assert res.tool_calls_used == 1
    assert len(res.final.hypotheses) == 1
    # 验证回退到 anthropic 时历史已被折叠，不含深色推理残留
    ant_msgs = ant.requests[0].request.messages
    assert all(m.role != "assistant" for m in ant_msgs)
    assert any("已经完成的工具调用记录" in (m.content or "") for m in ant_msgs)

    # 2. 验证 to_strict_schema 与 collapse_history
    strict_sch = to_strict_schema(PlanOutput)
    assert strict_sch["additionalProperties"] is False
    assert set(strict_sch["required"]) == {"hypotheses", "notes"}
    collapsed = collapse_history(res.transcript)
    assert collapsed[0].role == "system"

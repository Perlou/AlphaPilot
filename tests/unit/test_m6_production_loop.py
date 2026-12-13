"""M6 生产闭环离线单元测试：Monitor Graph（含 faithfulness 与白名单校验）、HS300 刷新与 Scheduler。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from alphapilot.agents.monitor.graph import run_monitor_graph
from alphapilot.agents.monitor.state import Evidence, MonitorCollection, MonitorDeps
from alphapilot.data.lake import Lake
from alphapilot.data.refresh import refresh_lake
from alphapilot.llm import (
    Accounting,
    FakeProvider,
    FakeScript,
    InMemoryAccountingStore,
    LLMCache,
    LLMRouter,
    load_llm_config,
)
from alphapilot.llm.cache import InMemoryCacheBackend
from alphapilot.worker.scheduler import SHANGHAI_TZ, TradingScheduler, is_cn_trading_day


class _FakeMonitorPort:
    def __init__(self, col: MonitorCollection) -> None:
        self._col = col
        self.submitted: list[dict[str, Any]] = []
        self.guardrails: list[dict[str, Any]] = []
        self._seen_fps: set[str] = set()

    async def collect(self, *, as_of: str, account: str, strategy_version_id: str) -> MonitorCollection:
        _ = (as_of, account, strategy_version_id)
        return self._col

    async def submit_ops_proposal(
        self,
        *,
        action: str,
        fingerprint: str,
        payload: dict[str, Any],
        as_of: str,
    ) -> str | None:
        if fingerprint in self._seen_fps:
            return None
        self._seen_fps.add(fingerprint)
        apv_id = f"apv_test_{len(self.submitted) + 1}"
        self.submitted.append(
            {"id": apv_id, "action": action, "fingerprint": fingerprint, "payload": payload, "as_of": as_of}
        )
        return apv_id

    async def record_guardrail(self, *, thread_id: str, code: str, message: str, detail: dict[str, Any]) -> None:
        self.guardrails.append({"thread_id": thread_id, "code": code, "message": message, "detail": detail})


def _make_fake_monitor_router(script_dict: dict[str, Any]) -> LLMRouter:
    cfg = load_llm_config(Path("configs/llm.yaml"))
    # 让 monitor 角色在测试中走 fake:scripted
    cfg.roles["monitor"].chain = ["fake:scripted"]
    return LLMRouter(
        cfg,
        providers={"fake": FakeProvider(FakeScript(script_dict))},
        accounting=Accounting(budget=cfg.budget, store=InMemoryAccountingStore()),
        cache=LLMCache(mode="off", backend=InMemoryCacheBackend()),
    )


def _sample_collection(*, with_alert: bool, kill_switch_active: bool = False) -> MonitorCollection:
    evs = [
        Evidence(
            evidence_id="ev:nav:2026-11-06",
            kind="nav",
            subject="paper-main",
            as_of="2026-11-06",
            values={"nav": 1.0425, "daily_ret": -0.012, "cum_return": 0.0425, "current_drawdown": -0.025},
            source="ap.nav_daily:paper-main:2026-11-06",
        ),
        Evidence(
            evidence_id="ev:reconcile:2026-11-06",
            kind="reconcile",
            subject="paper-main",
            as_of="2026-11-06",
            values={"reconciled": True, "n_diffs": 0.0},
            source="ap.nav_daily:paper-main:2026-11-06",
        ),
        Evidence(
            evidence_id="ev:killswitch:2026-11-06",
            kind="killswitch",
            subject="global",
            as_of="2026-11-06",
            values={"engaged": kill_switch_active},
            source="ap.kill_switch_state:global",
        ),
    ]
    alert_keys: list[str] = []
    if with_alert:
        alert_keys = ["factor.lowvol"]
        evs.append(
            Evidence(
                evidence_id="ev:alert:1",
                kind="alert",
                subject="factor.lowvol",
                as_of="2026-11-06",
                values={"severity": "P2", "message": "因子 lowvol 近期 IC 转负"},
                source="ap.alerts:1",
            )
        )
    return MonitorCollection(
        evidence=evs,
        alert_keys=alert_keys,
        kill_switch_active=kill_switch_active,
        production_factors={"lowvol", "ep"},
        valid_trading_dates={"2026-11-06"},
    )


@pytest.mark.asyncio
async def test_monitor_graph_no_alerts_skips_diagnose_and_passes_faithfulness() -> None:
    """无告警时 Monitor Graph 跳过 diagnose/propose，直接产出通过 faithfulness 的确定性日报。"""
    port = _FakeMonitorPort(_sample_collection(with_alert=False))
    deps = MonitorDeps(router=None, data_port=port)
    state = await run_monitor_graph(
        deps,
        run_id="monitor:2026-11-06",
        as_of="2026-11-06",
        account="paper-main",
        strategy_version_id="sv_active_1",
    )
    assert state["status"] == "completed"
    assert state["faithfulness_passed"] is True
    assert state["diagnoses"] == []
    assert state["proposals"] == []
    assert port.submitted == []
    assert "1.0425" in (state["report_md"] or "")


@pytest.mark.asyncio
async def test_monitor_graph_validates_proposals_and_recovers_from_fabricated_numbers() -> None:
    """验证白名单对象存在性校验、kill-switch 丢弃 pause_strategy、以及伪造数字被拦截后兜底通过 faithfulness。"""
    port = _FakeMonitorPort(_sample_collection(with_alert=True, kill_switch_active=True))
    router = _make_fake_monitor_router(
        {
            "meta": {"name": "monitor_test"},
            "monitor": [
                # 1. diagnose：包含 1 条合法证据 + 1 条编造 evidence_id 的 cause
                {
                    "json": {
                        "diagnoses": [
                            {
                                "alert_key": "factor.lowvol",
                                "causes": [
                                    {
                                        "cause": "风格切换导致低波动回撤",
                                        "likelihood": "medium",
                                        "evidence_ids": ["ev:alert:1", "ev:nav:2026-11-06"],
                                    },
                                    {
                                        "cause": "编造证据测试",
                                        "likelihood": "high",
                                        "evidence_ids": ["ev:does_not_exist"],
                                    },
                                ],
                                "data_gaps": ["缺少风格归因"],
                            }
                        ]
                    }
                },
                # 2. propose：含被 kill-switch 拦截的 pause_strategy、不存在因子 retire_factor、与 1 条合法 reduce_gross
                {
                    "json": {
                        "proposals": [
                            {
                                "params": {
                                    "action": "pause_strategy",
                                    "strategy_version_id": "sv_active_1",
                                    "scope": "all",
                                },
                                "rationale": "暂停策略",
                                "evidence_ids": ["ev:alert:1"],
                                "addresses_alerts": ["factor.lowvol"],
                                "urgency": "today",
                            },
                            {
                                "params": {"action": "retire_factor", "factor_name": "nonexistent_factor"},
                                "rationale": "下线不存在因子",
                                "evidence_ids": ["ev:alert:1"],
                                "addresses_alerts": ["factor.lowvol"],
                                "urgency": "this_week",
                            },
                            {
                                "params": {"action": "reduce_gross", "target_gross": 0.6},
                                "rationale": "降低总仓位控制短期波动",
                                "evidence_ids": ["ev:alert:1", "ev:nav:2026-11-06"],
                                "addresses_alerts": ["factor.lowvol"],
                                "urgency": "today",
                            },
                        ]
                    }
                },
                # 3. report 首次草稿：故意编造未出现在 Evidence 中的数字 99.88%
                {
                    "json": {
                        "markdown_template": (
                            "<!-- section:overview -->\n## 概览\n净值大涨 99.88%。\n"
                            "<!-- section:alerts -->\n## 告警\n无\n"
                            "<!-- section:proposals -->\n## 建议\n无\n"
                            "<!-- section:factors -->\n## 因子\n无\n"
                            "<!-- section:execution -->\n## 执行\n无\n"
                            "<!-- section:data -->\n## 数据\n无\n"
                            "<!-- section:killswitch -->\n## Kill-Switch\n已暂停\n"
                        )
                    }
                },
                # 4. report 重写草稿：仍然编造数字 77.77%，验证触发确定性兜底日报
                {
                    "json": {
                        "markdown_template": (
                            "<!-- section:overview -->\n## 概览\n仍有编造 77.77%。\n"
                            "<!-- section:alerts -->\n## 告警\n无\n"
                            "<!-- section:proposals -->\n## 建议\n无\n"
                            "<!-- section:factors -->\n## 因子\n无\n"
                            "<!-- section:execution -->\n## 执行\n无\n"
                            "<!-- section:data -->\n## 数据\n无\n"
                            "<!-- section:killswitch -->\n## Kill-Switch\n已暂停\n"
                        )
                    }
                },
            ],
        }
    )

    deps = MonitorDeps(router=router, data_port=port)
    state = await run_monitor_graph(
        deps,
        run_id="monitor:2026-11-06",
        as_of="2026-11-06",
        account="paper-main",
        strategy_version_id="sv_active_1",
    )

    # diagnose 过滤了编造的 evidence_id，仅保留合法 cause
    assert len(state["diagnoses"]) == 1
    assert len(state["diagnoses"][0].causes) == 1
    assert state["diagnoses"][0].causes[0].cause == "风格切换导致低波动回撤"

    # propose 丢弃了 pause_strategy（kill-switch 激活）与不存在因子，仅提交 reduce_gross
    assert len(port.submitted) == 1
    assert port.submitted[0]["action"] == "reduce_gross"
    assert len(port.guardrails) == 2
    assert all(g["code"] == "E_OPS_INVALID" for g in port.guardrails)

    # 经过 1 次重写后仍编造数字 → 自动切换确定性兜底日报，最终 faithfulness 必须通过且不含编造数字
    assert state["report_rewrites"] == 1
    assert state["faithfulness_passed"] is True
    assert "99.88%" not in (state["report_md"] or "")
    assert "77.77%" not in (state["report_md"] or "")
    assert "1.0425" in (state["report_md"] or "")


def test_refresh_lake_hs300_offline_with_known_biases(tmp_path: Path) -> None:
    """离线测试 HS300 刷新：写入 CAS Parquet、校验快照哈希并附带幸存者偏差披露。"""
    dates = pd.bdate_range("2025-01-02", periods=10)

    class _StubDaily:
        name = "stub_daily"

        def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
            _ = (start, end)
            return pd.DataFrame(
                {
                    "symbol": symbol,
                    "date": dates,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.8,
                    "close": 10.2,
                    "volume": 100_000.0,
                    "amount": 1_020_000.0,
                }
            )

    class _StubAdj:
        def fetch_adj_factor(self, symbol: str) -> pd.DataFrame:
            _ = symbol
            return pd.DataFrame({"date": dates[:1], "adj_factor": [1.0]})

    class _StubIndex:
        name = "stub_index"

        def fetch_index(self, code: str, start: date, end: date) -> pd.DataFrame:
            _ = (start, end)
            return pd.DataFrame(
                {
                    "symbol": code,
                    "date": dates,
                    "open": 3800.0,
                    "high": 3850.0,
                    "low": 3780.0,
                    "close": 3820.0,
                    "volume": 1_000_000.0,
                    "amount": 3_800_000_000.0,
                }
            )

    class _StubUniverse:
        def fetch_constituents(self, index_code: str) -> pd.DataFrame:
            assert index_code == "000300"
            return pd.DataFrame(
                {
                    "成分券代码": ["600519", "000001", "300750"],
                    "成分券名称": ["贵州茅台", "平安银行", "宁德时代"],
                    "所处行业": ["白酒Ⅱ", "银行Ⅱ", "电池"],
                }
            )

    lake = Lake(tmp_path / "lake")
    rep = refresh_lake(
        lake,
        universe_id="hs300_current",
        end_date=date(2025, 1, 15),
        daily_source=_StubDaily(),
        adj_source=_StubAdj(),
        index_source=_StubIndex(),
        universe_source=_StubUniverse(),
        create_snap=True,
    )

    assert rep.symbols_requested == 3
    assert rep.symbols_updated == 3
    assert rep.symbols_failed == []
    assert rep.snapshot_id is not None
    assert rep.snapshot_id.startswith("snap_")
    assert rep.verify_errors == []
    bias_codes = {b.code for b in rep.known_biases}
    assert any("survivor" in c.lower() or "constituent" in c.lower() for c in bias_codes)


class _FakeHolidayCal:
    def __init__(self, holidays: set[date]) -> None:
        self._holidays = holidays

    def is_cn_holiday(self, day: date) -> bool | None:
        return day in self._holidays


@pytest.mark.asyncio
async def test_scheduler_trading_day_and_1630_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 TradingScheduler 仅在非节假日交易日 16:30 后投递一次幂等任务。"""
    cal = _FakeHolidayCal({date(2026, 10, 1)})
    assert is_cn_trading_day(date(2026, 10, 1), calendar=cal) is False  # 法定节假日
    assert is_cn_trading_day(date(2026, 12, 12), calendar=cal) is False  # 周六
    assert is_cn_trading_day(date(2026, 12, 14), calendar=cal) is True  # 周一

    enqueued: list[tuple[str, str, dict[str, Any]]] = []

    class _DummySession:
        async def __aenter__(self) -> _DummySession:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def _fake_enqueue(_s: Any, *, kind: str, payload: dict[str, Any], unique_key: str) -> int:
        enqueued.append((kind, unique_key, payload))
        return len(enqueued)

    monkeypatch.setattr("alphapilot.worker.scheduler.enqueue_job_async", _fake_enqueue)

    # 16:29 不触发
    sched_early = TradingScheduler(
        _DummySession,  # type: ignore[arg-type]
        now_fn=lambda: datetime(2026, 12, 14, 16, 29, tzinfo=SHANGHAI_TZ),
        calendar=cal,
    )
    assert await sched_early.tick_once() is None
    assert enqueued == []

    # 16:30 触发一次，重复 tick 幂等不重复投递
    sched_due = TradingScheduler(
        _DummySession,  # type: ignore[arg-type]
        now_fn=lambda: datetime(2026, 12, 14, 16, 30, tzinfo=SHANGHAI_TZ),
        calendar=cal,
    )
    jid = await sched_due.tick_once()
    assert jid == 1
    assert await sched_due.tick_once() is None
    assert len(enqueued) == 1
    assert enqueued[0][0] == "data.update"
    assert enqueued[0][1] == "data.update:2026-12-14:sched"
    assert enqueued[0][2]["chain"] is True

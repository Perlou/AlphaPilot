"""FastAPI + Worker + SSE + AsyncPostgresSaver 端到端闭环集成测试（I5, I6）。

完整验证：
登录（JWT Cookie + CSRF + Refresh 轮换）→ 创建 API Key → POST /runs (Idempotency-Key)
→ Worker research.start (AsyncPostgresSaver) → SSE 补发 (Last-Event-ID)
→ 审批护栏校验 (researcher 403 / 缺 If-Match 428 / 错版本 412 / hard_fail 409)
→ 批准 holdout → Worker research.resume → API Key HOLDOUT 脱敏 (X-Redacted: holdout)
→ 批准 register → Worker research.resume → 因子 approved → 合成数据 promote 409
→ SSE 终态 204 → audit verify ok。
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from alphapilot.api.app import create_app
from alphapilot.core.settings import Settings
from alphapilot.db.engine import (
    create_async_engine_ap,
    create_sync_engine,
    make_async_session_factory,
    make_sync_session_factory,
)
from alphapilot.llm import FakeProvider, FakeScript, LLMConfig, Provider
from alphapilot.services.checkpointer import open_async_checkpointer
from alphapilot.worker.handlers import ResearchJobHandler
from alphapilot.worker.runner import WorkerRunner
from tests.agent.conftest import compliant_report_draft, make_planted_panel
from tests.integration.conftest import seed_snapshot_and_split, seed_users

pytestmark = pytest.mark.integration


def _e2e_fake_script() -> FakeScript:
    """能稳定产出合格低波动+低换手候选（+1 个硬失败反转候选）并走通全链路的确定性脚本。"""
    return FakeScript(
        {
            "meta": {"name": "m4_e2e_fake", "knowledge_cutoff": "2026-08-13"},
            "planner": [
                {"tool_calls": [{"name": "data_describe", "args": {}}]},
                {
                    "submit": {
                        "hypotheses": [
                            {
                                "statement": "低波动股票长期风险调整收益更优",
                                "rationale": "高波动标的受散户追捧估值偏高，低波动组合更稳健",
                                "family": "volatility",
                                "expected_sign": 1,
                                "fields_hint": ["ret"],
                            },
                            {
                                "statement": "短期大幅反转在横截面上具备显著超额收益",
                                "rationale": "流动性冲击造成的短期超跌在后续交易日逐步均值回归",
                                "family": "reversal",
                                "expected_sign": 1,
                                "fields_hint": ["ret"],
                            },
                            {
                                "statement": "低换手率股票存在稳定的流动性折价溢价",
                                "rationale": "过度交易标的定价偏高，低换手标的长期超额收益显著",
                                "family": "liquidity",
                                "expected_sign": 1,
                                "fields_hint": ["turnover"],
                            },
                        ]
                    }
                },
            ],
            "coder": [
                {"json": {"expr": "-ts_std(ret, 20)", "explanation": "20日低波动"}},
                {"json": {"expr": "-ts_sum(ret, 5)", "explanation": "5日短期反转"}},
                {"json": {"expr": "-ts_mean(turnover, 20)", "explanation": "20日低换手"}},
                {"json": {"expr": "-ts_mean(turnover, 10)", "explanation": "10日低换手"}},
            ],
            "critic": [{"json": {"comments": [{"key": "*", "comment": "经济逻辑清晰，建议审慎复核留出集。"}]}}],
            "reporter": [{"json": compliant_report_draft("M4 端到端研究报告")}],
        }
    )


def _make_strong_panel(snapshot_id: str) -> tuple[Any, list[str]]:
    """使用植入强低波动+低换手信号的合成面板（无前视偏差），确保稳过全门槛。"""
    panel = make_planted_panel(n_stocks=60, n_days=1200, seed=102, plant_lowvol=True, plant_lowturn=True)
    panel.snapshot_id = snapshot_id
    return panel, ["synthetic_data"]


@pytest.mark.asyncio
async def test_i5_i6_full_api_sse_approval_worker_closed_loop(test_settings: Settings) -> None:  # noqa: PLR0915
    """I5 & I6: 全链路闭环（登录 -> 创建 run -> Worker -> SSE -> 审批护栏 -> 恢复 -> 因子 approved -> 审计校验）。"""
    snap_id, split_id = seed_snapshot_and_split(test_settings.database_url, is_synthetic=True)
    await seed_users(test_settings)

    app = create_app(test_settings, start_event_hub=False)
    transport = httpx.ASGITransport(app=app)

    aeng = create_async_engine_ap(test_settings.database_url, pool_size=4)
    asf = make_async_session_factory(aeng)
    seng = create_sync_engine(test_settings.database_url, pool_size=4)
    ssf = make_sync_session_factory(seng)

    def _prov_factory(_cfg: LLMConfig, _rcfg: dict[str, Any]) -> dict[str, Provider]:
        return {"fake": FakeProvider(_e2e_fake_script())}

    cached_panel = _make_strong_panel(snap_id)

    try:
        async with (
            open_async_checkpointer(test_settings.database_url) as checkpointer,
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as client,
        ):
            handler = ResearchJobHandler(
                settings=test_settings,
                async_sf=asf,
                sync_sf=ssf,
                checkpointer=checkpointer,
                panel_loader=lambda _sid: cached_panel,
                provider_factory=_prov_factory,
            )
            worker = WorkerRunner(
                database_url=test_settings.database_url,
                session_factory=asf,
                handlers={"research.start": handler.handle, "research.resume": handler.handle},
                enable_reaper=False,
            )

            # 1. 健康检查
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.get("/readyz")).status_code == 200
            assert (await client.get("/metrics")).status_code == 200

            # 2. 登录（admin）+ CSRF 双重提交校验 + Refresh 轮换
            login_resp = await client.post(
                "/api/v1/auth/login", json={"username": "admin_u", "password": "Password123!"}
            )
            assert login_resp.status_code == 200
            csrf_token = login_resp.json()["csrf_token"]
            old_rt = client.cookies.get("ap_rt")
            assert old_rt is not None

            # 缺少 X-CSRF-Token 的写请求必须 403
            no_csrf = await client.post("/api/v1/me/api-keys", json={"name": "k-bad"})
            assert no_csrf.status_code == 403
            assert no_csrf.headers["content-type"].startswith("application/problem+json")

            # 带 X-CSRF-Token 创建普通 API Key（无 holdout:read）
            key_resp = await client.post(
                "/api/v1/me/api-keys",
                json={"name": "cli-test", "role": "researcher", "scopes": []},
                headers={"X-CSRF-Token": csrf_token},
            )
            assert key_resp.status_code == 201
            api_key_secret = key_resp.json()["secret"]
            assert api_key_secret.startswith("ap_")

            # Refresh 轮换后旧 refresh token 不可复用
            ref_resp = await client.post("/api/v1/auth/refresh")
            assert ref_resp.status_code == 200
            csrf_token = ref_resp.json()["csrf_token"]

            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as replay_cli:
                replay_cli.cookies.set("ap_rt", old_rt, path="/api/v1/auth")
                r_reused = await replay_cli.post("/api/v1/auth/refresh")
                assert r_reused.status_code == 401

            # 3. 创建 run（Idempotency-Key 幂等复用与冲突检测）
            run_body = {
                "goal": "发现A股短期反转与低波动因子",
                "snapshot_id": snap_id,
                "split_id": split_id,
                "max_trials": 10,
                "max_llm_usd": 5.0,
                "holdout_limit": 2,
                "llm_overrides": {"*": "fake:scripted"},
            }
            r1 = await client.post(
                "/api/v1/runs",
                json=run_body,
                headers={"X-CSRF-Token": csrf_token, "Idempotency-Key": "idem-e2e-1"},
            )
            assert r1.status_code == 202
            run_id = r1.json()["id"]

            r1_dup = await client.post(
                "/api/v1/runs",
                json=run_body,
                headers={"X-CSRF-Token": csrf_token, "Idempotency-Key": "idem-e2e-1"},
            )
            assert r1_dup.status_code == 202
            assert r1_dup.json()["id"] == run_id

            r1_conflict = await client.post(
                "/api/v1/runs",
                json={**run_body, "goal": "完全不同的研究目标"},
                headers={"X-CSRF-Token": csrf_token, "Idempotency-Key": "idem-e2e-1"},
            )
            assert r1_conflict.status_code == 409

            # 4. Worker 执行 research.start → 到达 gate_holdout 并暂停在 awaiting_approval
            job1 = await worker.process_one()
            assert job1 is not None
            assert job1.kind == "research.start"

            run_after_start = (await client.get(f"/api/v1/runs/{run_id}")).json()
            assert run_after_start["status"] == "awaiting_approval"

            # 5. 获取 pending holdout 审批单并验证护栏（researcher 403 / 缺 If-Match 428 / 错版本 412）
            apv_list = (await client.get("/api/v1/approvals?status=pending&kind=holdout")).json()["items"]
            assert len(apv_list) == 1
            ho_apv_id = apv_list[0]["id"]
            ho_detail_resp = await client.get(f"/api/v1/approvals/{ho_apv_id}")
            assert ho_detail_resp.status_code == 200
            ho_detail = ho_detail_resp.json()
            ho_etag = ho_detail_resp.headers["etag"]
            approvable_keys = [it["candidate_key"] for it in ho_detail["items"] if not it["hard_fail"]]
            assert approvable_keys, f"未发现可审批候选：{ho_detail['items']}"

            # researcher 角色审批 → 403
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as res_cli:
                res_resp = await res_cli.post(
                    f"/api/v1/approvals/{ho_apv_id}/decision",
                    json={
                        "decision": "approve",
                        "reason": "研究员越权尝试审批通过",
                        "selected_candidate_keys": approvable_keys[:1],
                    },
                    headers={"X-API-Key": api_key_secret, "If-Match": ho_etag},
                )
                assert res_resp.status_code == 403

            # 缺少 If-Match → 428
            no_ifm = await client.post(
                f"/api/v1/approvals/{ho_apv_id}/decision",
                json={
                    "decision": "approve",
                    "reason": "缺少版本头测试审批理由",
                    "selected_candidate_keys": approvable_keys[:1],
                },
                headers={"X-CSRF-Token": csrf_token},
            )
            assert no_ifm.status_code == 428

            # 错误 If-Match → 412
            bad_ifm = await client.post(
                f"/api/v1/approvals/{ho_apv_id}/decision",
                json={
                    "decision": "approve",
                    "reason": "版本冲突测试审批理由",
                    "selected_candidate_keys": approvable_keys[:1],
                },
                headers={"X-CSRF-Token": csrf_token, "If-Match": '"999"'},
            )
            assert bad_ifm.status_code == 412

            # 若存在 hard_fail 候选，尝试批准它必须返回 409 hard-fail-approve
            hf_keys = [it["candidate_key"] for it in ho_detail["items"] if it["hard_fail"]]
            if hf_keys:
                hf_resp = await client.post(
                    f"/api/v1/approvals/{ho_apv_id}/decision",
                    json={
                        "decision": "approve",
                        "reason": "尝试强行批准硬失败候选",
                        "selected_candidate_keys": [hf_keys[0]],
                    },
                    headers={"X-CSRF-Token": csrf_token, "If-Match": ho_etag},
                )
                assert hf_resp.status_code == 409

            # 6. 正确批准 holdout → Worker 执行 research.resume → 暂停在 gate_register
            ok_ho = await client.post(
                f"/api/v1/approvals/{ho_apv_id}/decision",
                json={
                    "decision": "approve",
                    "reason": "样本内与多重检验指标均达标，批准进入留出集验证",
                    "selected_candidate_keys": approvable_keys[:1],
                },
                headers={"X-CSRF-Token": csrf_token, "If-Match": ho_etag},
            )
            assert ok_ho.status_code == 200
            assert ok_ho.json()["status"] == "approved"

            job2 = await worker.process_one()
            assert job2 is not None
            assert job2.kind == "research.resume"

            # 7. 验证 API Key 无 holdout:read 时自动脱敏 HOLDOUT trials 并返回 X-Redacted: holdout
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as key_cli:
                tr_key_resp = await key_cli.get(
                    f"/api/v1/runs/{run_id}/trials",
                    headers={"X-API-Key": api_key_secret},
                )
                assert tr_key_resp.status_code == 200
                assert tr_key_resp.headers.get("x-redacted") == "holdout"
                assert all(t["window"] == "IS" for t in tr_key_resp.json()["items"])

            # JWT Cookie 用户可见 HOLDOUT trials
            tr_jwt_resp = await client.get(f"/api/v1/runs/{run_id}/trials")
            assert tr_jwt_resp.status_code == 200
            assert any(t["window"] == "HOLDOUT" for t in tr_jwt_resp.json()["items"])

            # 8. 批准 register 审批 → Worker 执行 research.resume → 因子 approved、run completed
            reg_list = (await client.get("/api/v1/approvals?status=pending&kind=register")).json()["items"]
            assert len(reg_list) == 1
            reg_apv_id = reg_list[0]["id"]
            reg_detail_resp = await client.get(f"/api/v1/approvals/{reg_apv_id}")
            reg_detail = reg_detail_resp.json()
            reg_etag = reg_detail_resp.headers["etag"]
            reg_keys = [it["candidate_key"] for it in reg_detail["items"] if not it["hard_fail"]]
            assert reg_keys

            ok_reg = await client.post(
                f"/api/v1/approvals/{reg_apv_id}/decision",
                json={
                    "decision": "approve",
                    "reason": "留出集与回测报告通过审查，批准登记入库",
                    "selected_candidate_keys": reg_keys[:1],
                    "names": {reg_keys[0]: "rev_e2e_approved"},
                },
                headers={"X-CSRF-Token": csrf_token, "If-Match": reg_etag},
            )
            assert ok_reg.status_code == 200
            assert ok_reg.json()["status"] == "approved"

            job3 = await worker.process_one()
            assert job3 is not None
            assert job3.kind == "research.resume"

            final_run = (await client.get(f"/api/v1/runs/{run_id}")).json()
            assert final_run["status"] == "completed"
            assert final_run["outcome"] == "registered"

            # 9. 验证报告、因子库与合成数据 promote 护栏（409）
            rep_resp = await client.get(f"/api/v1/runs/{run_id}/report")
            assert rep_resp.status_code == 200
            assert rep_resp.json()["faithfulness_passed"] is True

            facs = (await client.get("/api/v1/factors?status=approved")).json()["items"]
            approved_fac = next((f for f in facs if f["name"] == "rev_e2e_approved"), None)
            assert approved_fac is not None

            promote_syn = await client.post(
                f"/api/v1/factors/{approved_fac['id']}/promote",
                json={"rationale": "尝试将合成数据因子上线"},
                headers={"X-CSRF-Token": csrf_token},
            )
            assert promote_syn.status_code == 409

            # 10. I5: SSE 历史补发（Last-Event-ID）与终态 204
            sse_full = await client.get(f"/api/v1/runs/{run_id}/events")
            assert sse_full.status_code == 200
            event_ids = [
                int(line.removeprefix("id: ").strip()) for line in sse_full.text.splitlines() if line.startswith("id: ")
            ]
            assert len(event_ids) >= 5
            assert event_ids == sorted(event_ids)

            mid_id = event_ids[len(event_ids) // 2]
            sse_catchup = await client.get(
                f"/api/v1/runs/{run_id}/events",
                headers={"Last-Event-ID": str(mid_id)},
            )
            assert sse_catchup.status_code == 200
            catchup_ids = [
                int(line.removeprefix("id: ").strip())
                for line in sse_catchup.text.splitlines()
                if line.startswith("id: ")
            ]
            assert catchup_ids == [i for i in event_ids if i > mid_id]

            # 终态且无新事件 → 204 No Content
            sse_done = await client.get(
                f"/api/v1/runs/{run_id}/events",
                headers={"Last-Event-ID": str(event_ids[-1])},
            )
            assert sse_done.status_code == 204

            # 11. 审计链校验通过
            audit_resp = await client.post("/api/v1/admin/audit/verify", headers={"X-CSRF-Token": csrf_token})
            assert audit_resp.status_code == 200
            assert audit_resp.json()["ok"] is True
            assert audit_resp.json()["checked_rows"] >= 5

            # 确认 llm_calls 和 backtests 均已落库
            usage = (await client.get(f"/api/v1/llm/usage?run_id={run_id}")).json()
            assert usage["totals"]["calls"] >= 3
            bts = (await client.get(f"/api/v1/backtests?run_id={run_id}")).json()["items"]
            assert len(bts) >= 1
    finally:
        await aeng.dispose()
        seng.dispose()
        # 显式关闭 app container 的异步引擎
        await app.state.container.engine.dispose()

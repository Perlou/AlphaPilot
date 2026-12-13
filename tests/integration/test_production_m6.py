"""M6 生产闭环真实 PostgreSQL 16 集成测试。

覆盖 ROADMAP M6 全部验收点：
1. 已批准 DSL 因子 promote 审批 → 自动编译/生成新 strategy_version（seq+1）并将旧版本置 superseded；
2. replay 信任边界：触及封存窗口无开关被拒（SealedWindowError）；admin 加 allow_sealed_window 写 trial 与审计；
3. replay 产出 nav_daily、orders、trades、positions_daily 且全部对账通过（reconciled=True）；
4. 模拟 Worker 中途崩溃后重跑同一交易日：结果幂等，无重复订单与成交；
5. 确定性 P1 Kill-Switch 触发阻断交易 → Monitor Graph（FakeLLM）生成通过 faithfulness 的日报并创建 ops_action 审批
   → 管理员审批 reduce_gross & release_kill_switch → 审计哈希链校验完整。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import text

from alphapilot.core.errors import SealedWindowError
from alphapilot.core.settings import Settings
from alphapilot.db.audit import verify_audit_chain_async
from alphapilot.db.engine import create_async_engine_ap, make_async_session_factory, set_tx_vars_async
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
from alphapilot.quant.dsl.canonical import canonical_form
from alphapilot.services.approvals_pg import PgApprovalService
from alphapilot.services.auth import Principal
from alphapilot.services.catalog import FactorsService
from alphapilot.services.monitor import MonitorDailyService
from alphapilot.services.ops import OpsQueryService
from alphapilot.services.paper import PaperTradingService, engage_deterministic_kill_switch
from alphapilot.services.strategy_versions import ensure_initial_strategy_version, get_active_strategy_version
from tests.agent.conftest import make_planted_panel
from tests.integration.conftest import seed_snapshot_and_split, seed_users

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_m6_full_production_closed_loop_on_postgres(test_settings: Settings) -> None:  # noqa: PLR0915
    """完整验证 M6 生产闭环：promote → strategy_version → replay → 崩溃重跑幂等 → kill-switch → Monitor。"""
    snap_id, split_id = seed_snapshot_and_split(test_settings.database_url, is_synthetic=False)
    users = await seed_users(test_settings)
    admin = Principal(
        user_id=str(users["admin"]["id"]),
        username="admin_u",
        display_name="Admin",
        role="admin",
        auth_kind="jwt",
    )

    panel = make_planted_panel(n_stocks=40, n_days=1200, seed=102, plant_lowvol=True, plant_lowturn=True)
    panel.snapshot_id = snap_id
    panel.is_synthetic = False

    aeng = create_async_engine_ap(test_settings.database_url, pool_size=4)
    asf = make_async_session_factory(aeng)

    try:
        # 1. 初始化 seq=1 策略版本，并插入一条非合成 approved DSL 因子准备上线
        expr = "-ts_std(ret, 20)"
        cform = canonical_form(expr)
        async with asf() as session:
            sv1 = await ensure_initial_strategy_version(session, created_by=admin.user_id)
            assert sv1["seq"] == 1

            # 先插入一条 origin_trial 满足 factors CHECK 约束
            trial_id = int(
                (
                    await session.execute(
                        text(
                            """
                            INSERT INTO ap.trials (
                              run_id, actor, tool, "window", range_start, range_end, split_id,
                              expr, canonical_expr, canonical_hash, canonical_version,
                              snapshot_id, horizon, sample_every, status, evidence_level,
                              idempotency_key
                            ) VALUES (
                              NULL, :actor, 'cli_backtest', 'IS', '2020-01-02', '2022-12-30', :sid,
                              :expr, :cexpr, :chash, 1,
                              :snap, 5, 5, 'ok', 'IS', 'm6_test_origin_trial'
                            ) RETURNING id
                            """
                        ),
                        {
                            "actor": admin.user_id,
                            "sid": split_id,
                            "expr": expr,
                            "cexpr": cform.expr,
                            "chash": cform.hash,
                            "snap": snap_id,
                        },
                    )
                ).scalar_one()
            )
            factor_id = int(
                (
                    await session.execute(
                        text(
                            """
                            INSERT INTO ap.factors (
                              name, kind, expr, canonical_hash, canonical_version,
                              family, description, status, origin_trial_id, snapshot_id,
                              is_synthetic, approved_at, created_by
                            ) VALUES (
                              'dsl_lowvol_m6', 'dsl', :expr, :chash, 1,
                              'volatility', 'M6 测试低波动 DSL 因子', 'approved', :tid, :snap,
                              false, :now, :cby
                            ) RETURNING id
                            """
                        ),
                        {
                            "expr": expr,
                            "chash": cform.hash,
                            "tid": trial_id,
                            "snap": snap_id,
                            "now": datetime.now(UTC),
                            "cby": admin.user_id,
                        },
                    )
                ).scalar_one()
            )

            # 发起 promote 审批并由 admin 批准
            promote_req = await FactorsService().request_promote(
                session,
                factor_id=factor_id,
                principal=admin,
                rationale="M6 验收：低波动 DSL 因子表现稳健，申请上线进入新策略版本",
            )
            apv_id = str(promote_req["approval_id"])
            await set_tx_vars_async(session, actor=admin.user_id, approval_id=apv_id, reason="批准上线")
            await PgApprovalService().decide(
                session,
                approval_id=apv_id,
                actor=admin,
                decision="approve",
                reason="M6 验收批准上线，自动生成包含 dsl_lowvol_m6 的新策略版本",
                if_match_version=1,
            )

            # 验证因子变为 production 且生成新活跃 strategy_version (seq=2)
            sv2 = await get_active_strategy_version(session)
            assert sv2 is not None
            assert sv2["seq"] == 2
            assert sv2["parent_id"] == sv1["id"]
            assert any(f["name"] == "dsl_lowvol_m6" and f["kind"] == "dsl" for f in sv2["factor_set"])
            await session.commit()

        # 2. 验证 replay 封存窗口护栏（无开关抛 SealedWindowError）
        paper_svc = PaperTradingService()
        cal = panel.dates
        # 取面板靠后的 3 个月末调仓日（落在 qtc09 holdout 封存段内，确保有充足训练窗口）
        m_ends = pd.DatetimeIndex(pd.Series(cal, index=cal).groupby([cal.year, cal.month]).last().to_numpy())
        replay_dates = [ts.date() for ts in m_ends[-5:-2]]
        r_start, r_end = replay_dates[0], replay_dates[-1]

        async with asf() as session:
            with pytest.raises(SealedWindowError):
                await paper_svc.replay_range(
                    session,
                    account_id="paper-m6",
                    start_date=r_start,
                    end_date=r_end,
                    panel=panel,
                    snapshot_id=snap_id,
                    actor=admin,
                    allow_sealed_window=False,
                    split_id=split_id,
                )
            await session.rollback()

        # 3. admin 带 allow_sealed_window 执行多日 replay（含 compile_to_factor DSL 因子）并验证对账全通过
        async with asf() as session:
            summaries = await paper_svc.replay_range(
                session,
                account_id="paper-m6",
                start_date=r_start,
                end_date=r_end,
                panel=panel,
                snapshot_id=snap_id,
                actor=admin,
                allow_sealed_window=True,
                split_id=split_id,
            )
            await session.commit()

        assert len(summaries) >= 2
        assert all(s.reconciled for s in summaries)
        assert all(s.status == "succeeded" for s in summaries)
        assert summaries[-1].nav > 0

        # 4. 模拟 Worker 崩溃后重跑同一交易日：验证幂等性（已完成重跑 + 模拟 running 中途崩溃重跑）
        target_td = summaries[-1].trade_date
        async with asf() as session:
            ord_before = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM ap.orders WHERE account_id = 'paper-m6' AND trade_date = :td"),
                        {"td": target_td},
                    )
                ).scalar_one()
            )
            trd_before = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM ap.trades WHERE account_id = 'paper-m6' AND trade_date = :td"),
                        {"td": target_td},
                    )
                ).scalar_one()
            )
            nav_before = float(
                (
                    await session.execute(
                        text("SELECT nav FROM ap.nav_daily WHERE account_id = 'paper-m6' AND trade_date = :td"),
                        {"td": target_td},
                    )
                ).scalar_one()
            )

            # 4a. 已完成状态下重跑 → 幂等复用
            rerun_ok = await paper_svc.run_day(
                session,
                account_id="paper-m6",
                trade_date=target_td,
                mode="replay",
                panel=panel,
                snapshot_id=snap_id,
            )
            assert rerun_ok.reused_idempotent is True
            assert rerun_ok.nav == pytest.approx(nav_before, rel=1e-9)

            # 4b. 模拟 Worker 在置为 succeeded 之前被 kill（状态残留在 running）后重跑
            await session.execute(
                text(
                    "UPDATE ap.pipeline_runs SET status = 'running' WHERE account_id = 'paper-m6' AND trade_date = :td"
                ),
                {"td": target_td},
            )
            rerun_crash = await paper_svc.run_day(
                session,
                account_id="paper-m6",
                trade_date=target_td,
                mode="replay",
                panel=panel,
                snapshot_id=snap_id,
            )
            assert rerun_crash.reused_idempotent is False
            assert rerun_crash.reconciled is True
            assert rerun_crash.nav == pytest.approx(nav_before, rel=1e-6)

            ord_after = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM ap.orders WHERE account_id = 'paper-m6' AND trade_date = :td"),
                        {"td": target_td},
                    )
                ).scalar_one()
            )
            trd_after = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM ap.trades WHERE account_id = 'paper-m6' AND trade_date = :td"),
                        {"td": target_td},
                    )
                ).scalar_one()
            )
            assert ord_after == ord_before
            assert trd_after == trd_before
            await session.commit()

        # 5. 确定性 P1 Kill-Switch 触发 → 后续交易日跳过下单 → Monitor Graph 生成日报并提出 ops_action
        next_td = m_ends[-2].date()
        async with asf() as session:
            await engage_deterministic_kill_switch(
                session,
                reason="M6 演练：模拟 P1 风险事件触发 Kill-Switch",
                trade_date=target_td,
                fingerprint=f"risk.drill:paper-m6:{target_td.isoformat()}",
                title="risk.drill",
                evidence={"account": "paper-m6"},
            )
            skipped = await paper_svc.run_day(
                session,
                account_id="paper-m6",
                trade_date=next_td,
                mode="replay",
                panel=panel,
                snapshot_id=snap_id,
            )
            assert skipped.status == "skipped_kill_switch"
            assert skipped.kill_switch_engaged is True
            assert skipped.n_orders == 0

            # 运行 Monitor Graph（使用 FakeLLM，产出日报并提议 reduce_gross；校验 faithfulness_passed=True）
            llm_cfg = load_llm_config(Path("configs/llm.yaml"))
            llm_cfg.roles["monitor"].chain = ["fake:scripted"]
            fake_router = LLMRouter(
                llm_cfg,
                providers={
                    "fake": FakeProvider(
                        FakeScript(
                            {
                                "meta": {"name": "m6_pg_monitor"},
                                "monitor": [
                                    {
                                        "json": {
                                            "diagnoses": [
                                                {
                                                    "alert_key": "risk.drill",
                                                    "causes": [
                                                        {
                                                            "cause": "演练触发 Kill-Switch 暂停交易",
                                                            "likelihood": "high",
                                                            "evidence_ids": [f"ev:killswitch:{target_td.isoformat()}"],
                                                        }
                                                    ],
                                                }
                                            ]
                                        }
                                    },
                                    {
                                        "json": {
                                            "proposals": [
                                                {
                                                    "params": {"action": "reduce_gross", "target_gross": 0.65},
                                                    "rationale": "复盘建议先将总仓位收紧至 0.65",
                                                    "evidence_ids": [f"ev:killswitch:{target_td.isoformat()}"],
                                                    "addresses_alerts": ["risk.drill"],
                                                    "urgency": "today",
                                                }
                                            ]
                                        }
                                    },
                                    # 直接测试由代码生成占位符的确定性兜底（空模板走兜底）
                                    {"json": {"markdown_template": ""}},
                                ],
                            }
                        )
                    )
                },
                accounting=Accounting(budget=llm_cfg.budget, store=InMemoryAccountingStore()),
                cache=LLMCache(mode="off", backend=InMemoryCacheBackend()),
            )
            rep = await MonitorDailyService().run_daily_report(
                session,
                trade_date=target_td,
                account_id="paper-m6",
                router=fake_router,
            )
            assert rep["faithfulness_passed"] is True
            assert len(rep["approval_ids"]) == 1

            # 批准 Monitor 提议的 reduce_gross 审批单 → 同步写入 app_settings['trading.target_gross']
            ops_apv_id = str(rep["approval_ids"][0])
            await PgApprovalService().decide(
                session,
                approval_id=ops_apv_id,
                actor=admin,
                decision="approve",
                reason="批准 Monitor 建议将模拟盘目标仓位上限调整为 0.65",
                if_match_version=1,
            )
            gross_val = (
                await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'trading.target_gross'"))
            ).scalar_one()
            assert float(gross_val) == pytest.approx(0.65)

            # 管理员申请并批准解除 Kill-Switch（最新 nav_daily.reconciled=True，允许解除）
            rel_req = await OpsQueryService(test_settings).request_release_kill_switch(
                session,
                scope="global",
                reason="已完成演练排查且最新一日持仓资金对账全部一致，申请解除交易暂停",
                principal=admin,
            )
            await PgApprovalService().decide(
                session,
                approval_id=str(rel_req["approval_id"]),
                actor=admin,
                decision="approve",
                reason="核对最新对账通过，管理员批准解除 Kill-Switch 恢复交易",
                if_match_version=1,
            )
            ks_after = await OpsQueryService(test_settings).get_kill_switch(session, scope="global")
            assert ks_after["engaged"] is False

            # 全链审计哈希校验完整无篡改
            audit_res = await verify_audit_chain_async(session)
            assert audit_res.ok is True
            assert audit_res.checked_rows >= 5
            await session.commit()
    finally:
        await aeng.dispose()

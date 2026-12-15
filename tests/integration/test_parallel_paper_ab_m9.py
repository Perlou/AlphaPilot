"""M9 真实 Postgres 16 集成测试：版本锁定账户、策略升版隔离、双版本并行回放与对齐 A/B 对比。"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.settings import Settings
from alphapilot.db.audit import verify_audit_chain_async
from alphapilot.db.engine import create_async_engine_ap, make_async_session_factory, set_tx_vars_async
from alphapilot.quant.dsl.canonical import canonical_form
from alphapilot.services.approvals_pg import PgApprovalService
from alphapilot.services.auth import Principal
from alphapilot.services.catalog import FactorsService
from alphapilot.services.paper import PaperTradingService
from alphapilot.services.paper_ab_query import PaperAbQueryService
from alphapilot.services.strategy_versions import ensure_initial_strategy_version, get_active_strategy_version
from tests.agent.conftest import make_planted_panel
from tests.integration.conftest import seed_snapshot_and_split, seed_users


async def _promote_dsl_factor(
    session: AsyncSession,
    *,
    name: str,
    expr: str,
    family: str,
    snap_id: str,
    split_id: str,
    admin: Principal,
    idem_key: str,
) -> dict[str, object]:
    cform = canonical_form(expr)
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
                      :snap, 5, 5, 'ok', 'IS', :idem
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
                    "idem": idem_key,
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
                      :name, 'dsl', :expr, :chash, 1,
                      :fam, 'M9 测试 DSL 因子', 'approved', :tid, :snap,
                      false, :now, :cby
                    ) RETURNING id
                    """
                ),
                {
                    "name": name,
                    "expr": expr,
                    "chash": cform.hash,
                    "fam": family,
                    "tid": trial_id,
                    "snap": snap_id,
                    "now": datetime.now(UTC),
                    "cby": admin.user_id,
                },
            )
        ).scalar_one()
    )
    req = await FactorsService().request_promote(
        session,
        factor_id=factor_id,
        principal=admin,
        rationale=f"M9 A/B 测试因子 {name} 上线申请",
    )
    apv_id = str(req["approval_id"])
    await set_tx_vars_async(session, actor=admin.user_id, approval_id=apv_id, reason="M9 批准上线")
    await PgApprovalService().decide(
        session,
        approval_id=apv_id,
        actor=admin,
        decision="approve",
        reason="M9 集成测试批准上线",
        if_match_version=1,
    )
    sv = await get_active_strategy_version(session)
    assert sv is not None
    return sv


@pytest.mark.integration
async def test_m9_parallel_paper_ab_pinned_versions_and_comparison_on_postgres(
    test_settings: Settings,
) -> None:
    snap_id, split_id = seed_snapshot_and_split(test_settings.database_url, is_synthetic=False)
    users = await seed_users(test_settings)
    admin = Principal(
        user_id=str(users["admin"]["id"]),
        username="admin_u",
        display_name="Admin",
        role="admin",
        auth_kind="jwt",
    )

    panel = make_planted_panel(n_stocks=40, n_days=1200, seed=109, plant_lowvol=True, plant_lowturn=True)
    panel.is_synthetic = False
    panel.snapshot_id = snap_id

    engine = create_async_engine_ap(test_settings.database_url, pool_size=4)
    sf = make_async_session_factory(engine)
    paper_svc = PaperTradingService()
    ab_svc = PaperAbQueryService()

    try:
        async with sf() as session:
            # 1. 创建 v1 与主账户 paper-main，并通过真实 promote 审批流生成 v2
            sv1 = await ensure_initial_strategy_version(session, created_by=admin.user_id)
            await paper_svc.ensure_account(
                session,
                account_id="paper-main",
                mode="forward",
                strategy_version_id=sv1["id"],
                pin_strategy_version=False,
            )

            sv2 = await _promote_dsl_factor(
                session,
                name="m9_lowvol_10",
                expr="-ts_std(ret, 10)",
                family="volatility",
                snap_id=snap_id,
                split_id=split_id,
                admin=admin,
                idem_key="m9_trial_v2",
            )
            assert sv2["seq"] == 2

            # 2. 创建 A/B 实验：Champion=v1 vs Challenger=v2（两个账户均 pin_strategy_version=true）
            exp = await ab_svc.create_experiment(
                session,
                name="v1 基线 vs v2 低波增强",
                champion_sv_id=str(sv1["id"]),
                challenger_sv_id=str(sv2["id"]),
                mode="forward",
                initial_cash=1_000_000.0,
                notes="M9 Postgres 16 集成验证",
                principal=admin,
            )

            # 3. 再次升版至 v3：paper-main 自动跟进 v3，而两个 A/B 锁定账户必须保持 v1/v2 纹丝不动！
            sv3 = await _promote_dsl_factor(
                session,
                name="m9_rev_5",
                expr="-ts_sum(ret, 5)",
                family="reversal",
                snap_id=snap_id,
                split_id=split_id,
                admin=admin,
                idem_key="m9_trial_v3",
            )
            assert sv3["seq"] == 3

            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, strategy_version_id, pin_strategy_version
                          FROM ap.paper_accounts
                         WHERE id IN ('paper-main', :a, :b)
                        """
                    ),
                    {"a": exp["champion_account_id"], "b": exp["challenger_account_id"]},
                )
            ).all()
            by_id = {str(r.id): (str(r.strategy_version_id), bool(r.pin_strategy_version)) for r in rows}
            assert by_id["paper-main"] == (str(sv3["id"]), False)
            assert by_id[exp["champion_account_id"]] == (str(sv1["id"]), True)
            assert by_id[exp["challenger_account_id"]] == (str(sv2["id"]), True)

            # 4. 在完全相同的面板与交易日区间上并行回放 Champion 与 Challenger
            start_d = date(2024, 1, 2)
            end_d = date(2024, 6, 28)
            rep = await paper_svc.replay_ab_experiment(
                session,
                experiment_id=exp["id"],
                start_date=start_d,
                end_date=end_d,
                panel=panel,
                snapshot_id=snap_id,
                actor=admin,
                allow_sealed_window=True,
            )
            assert rep["champion_days"] >= 3
            assert rep["challenger_days"] == rep["champion_days"]
            assert rep["all_reconciled"] is True

            # 5. 执行对齐 A/B 对比并验证小样本功效警示、重基准净值、实验列表与版本列表
            cmp_res = await ab_svc.compare_accounts(
                session,
                account_a=exp["champion_account_id"],
                account_b=exp["challenger_account_id"],
            )
            assert cmp_res["n_common_days"] == rep["champion_days"]
            assert cmp_res["series"][0]["champion_nav"] == 1.0
            assert cmp_res["series"][0]["challenger_nav"] == 1.0
            assert cmp_res["spread_metrics"] is not None
            assert any(w["code"] == "low_statistical_power" for w in cmp_res["warnings"])

            exps = await ab_svc.list_experiments(session)
            assert len(exps["items"]) == 1
            svs = await ab_svc.list_strategy_versions(session)
            assert [s["seq"] for s in svs["items"]] == [3, 2, 1]

            # 6. 校验审计哈希链 100% 完整
            report = await verify_audit_chain_async(session)
            assert report.ok is True
            await session.commit()
    finally:
        await engine.dispose()

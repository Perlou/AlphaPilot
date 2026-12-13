"""数据库级护栏与核心机制真实 Postgres 16 集成测试（I1, I2, I3, I4, I11, I14, I16）。"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command as alembic_cmd
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from alphapilot.core.settings import Settings
from alphapilot.db.audit import append_audit_sync, verify_audit_chain_sync
from alphapilot.db.engine import (
    create_async_engine_ap,
    create_sync_engine,
    make_async_session_factory,
    make_sync_session_factory,
)
from alphapilot.db.event_hub import EventHub
from alphapilot.db.jobs import claim_next_job, enqueue_job_async, reap_stale_jobs, requeue_graceful
from alphapilot.db.ledger import PgLedger
from alphapilot.db.repos import PgStores
from alphapilot.services.auth import Principal
from alphapilot.services.checkpointer import setup_checkpointer
from alphapilot.services.runs import RunsService
from alphapilot.tools.errors import HoldoutViolation, ToolErrorCode
from alphapilot.tools.ledger import TrialRecord
from alphapilot.worker.reaper import ReaperService
from tests.integration.conftest import make_alembic_cfg, seed_snapshot_and_split, seed_users

pytestmark = pytest.mark.integration


def test_i1_alembic_roundtrip_and_checkpointer_idempotent(migrated_db: str) -> None:
    """I1: upgrade head -> downgrade base -> upgrade head 与 setup-checkpointer 幂等性。"""
    cfg = make_alembic_cfg(migrated_db)
    alembic_cmd.downgrade(cfg, "base")
    alembic_cmd.upgrade(cfg, "head")
    # 连续两次 setup_checkpointer 幂等不报错
    asyncio.run(setup_checkpointer(migrated_db))
    asyncio.run(setup_checkpointer(migrated_db))

    eng = create_sync_engine(migrated_db, pool_size=2)
    try:
        with eng.connect() as conn:
            ap_tables = conn.execute(
                text("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'ap'")
            ).scalar_one()
            lg_tables = conn.execute(
                text("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'lg'")
            ).scalar_one()
            builtin_cnt = conn.execute(text("SELECT count(*) FROM ap.factors WHERE kind = 'builtin'")).scalar_one()
        assert int(ap_tables) >= 30
        assert int(lg_tables) >= 3
        assert int(builtin_cnt) == 10
    finally:
        eng.dispose()


@pytest.mark.asyncio
async def test_i2_jobs_skip_locked_dedup_and_reaper(migrated_db: str) -> None:
    """I2: jobs 并发 SKIP LOCKED 不重复领取、unique_key 幂等、reaper 回收超时租约与优雅归还。"""
    eng = create_async_engine_ap(migrated_db, pool_size=4)
    sf = make_async_session_factory(eng)
    try:
        async with sf() as s:
            j1 = await enqueue_job_async(s, kind="research.start", payload={"run_id": "run_a"}, unique_key="k1")
            j1_dup = await enqueue_job_async(s, kind="research.start", payload={"run_id": "run_a"}, unique_key="k1")
            j2 = await enqueue_job_async(s, kind="research.start", payload={"run_id": "run_b"}, unique_key="k2")
            await s.commit()
        assert j1 is not None
        assert j1_dup is None
        assert j2 is not None

        # 两个并发会话同时 SKIP LOCKED 领取，绝不拿到同一个 job
        async def _claim(wid: str) -> int | None:
            async with sf() as s:
                rec = await claim_next_job(s, worker_id=wid, kinds=("research.start",))
                await s.commit()
                return rec.id if rec is not None else None

        c1, c2 = await asyncio.gather(_claim("w1"), _claim("w2"))
        assert c1 is not None
        assert c2 is not None
        assert c1 != c2

        # 优雅退出归还 j1，attempts 回退为 0
        async with sf() as s:
            ok = await requeue_graceful(s, job_id=c1, worker_id="w1")
            await s.commit()
            assert ok
            row = (await s.execute(text("SELECT status::text, attempts FROM ap.jobs WHERE id = :id"), {"id": c1})).one()
            assert row[0] == "queued"
            assert int(row[1]) == 0

        # 制造 c2 心跳超时，reaper 将其回收为 queued
        async with sf() as s:
            await s.execute(
                text("UPDATE ap.jobs SET heartbeat_at = now() - interval '120 seconds' WHERE id = :id"),
                {"id": c2},
            )
            reaped = await reap_stale_jobs(s, lease_timeout_s=60)
            await s.commit()
        assert any(r[0] == c2 and r[2] == "queued" for r in reaped)
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_i3_trials_append_only_and_holdout_once(test_settings: Settings) -> None:
    """I3: trials 只追加 trigger 阻断 UPDATE/DELETE/TRUNCATE；trials_holdout_once 阻断二次 holdout。"""
    snap_id, split_id = seed_snapshot_and_split(test_settings.database_url)
    users = await seed_users(test_settings)
    admin_p = Principal(
        user_id=users["admin"]["id"], username="admin_u", display_name="Admin", role="admin", auth_kind="jwt"
    )

    aeng = create_async_engine_ap(test_settings.database_url, pool_size=2)
    asf = make_async_session_factory(aeng)
    try:
        async with asf() as s:
            run = await RunsService().create_run(
                s, principal=admin_p, goal="测试 trials 只追加与 holdout 唯一性", snapshot_id=snap_id, split_id=split_id
            )
            await s.commit()
    finally:
        await aeng.dispose()

    seng = create_sync_engine(test_settings.database_url, pool_size=2)
    ssf = make_sync_session_factory(seng)
    try:
        ledger = PgLedger(ssf)
        stores = PgStores(ssf)
        chash = hashlib.sha256(b"-ts_std(ret, 20)").hexdigest()

        res = ledger.reserve(run["id"], 1, pool="explore")
        rec = TrialRecord(
            trial_id=0,
            run_id=run["id"],
            tool="factor.evaluate",
            window="IS",
            canonical_hash=chash,
            expr="-ts_std(ret, 20)",
            snapshot_id=snap_id,
            split_id=split_id,
            horizon=5,
            sample_every=5,
            status="ok",
            idempotency_key=f"run:{run['id']}:eval:{chash}:{split_id}:5:5",
            created_at=datetime.now(UTC),
            p_value=0.01,
            icir=0.65,
            n_periods=100,
            metrics={"ic_mean": 0.04, "icir": 0.65, "t": 3.2},
            extra={"actor": "agent:coder"},
        )
        tid = ledger.append(rec, res, rec.idempotency_key)
        # 幂等键复用返回同一个 trial_id
        assert ledger.append(rec, None, rec.idempotency_key) == tid

        # UPDATE / DELETE / TRUNCATE 必须被 forbid_mutation trigger 拒绝
        for stmt in (
            "UPDATE ap.trials SET expr = 'tampered' WHERE id = :tid",
            "DELETE FROM ap.trials WHERE id = :tid",
            "TRUNCATE ap.trials CASCADE",
        ):
            with ssf() as s:
                with pytest.raises(DBAPIError, match="append-only"):
                    s.execute(text(stmt), {"tid": tid})
                s.rollback()

        # 创建一个 holdout 审批单用于绑定 HOLDOUT trial
        apv = stores.approvals.ensure_pending(
            run_id=run["id"],
            gate="holdout",
            round=0,
            payload={
                "candidates": [
                    {"trial_id": tid, "canonical_hash": chash, "candidate_key": chash[:12], "approvable": True}
                ],
                "holdout_limit": 2,
            },
        )
        ho_rec = TrialRecord(
            trial_id=0,
            run_id=run["id"],
            tool="holdout.evaluate",
            window="HOLDOUT",
            canonical_hash=chash,
            expr="-ts_std(ret, 20)",
            snapshot_id=snap_id,
            split_id=split_id,
            holdout_window_id="ho:2023-01-01:2025-02-14",
            horizon=5,
            sample_every=5,
            status="ok",
            idempotency_key=f"run:{run['id']}:ho:{chash}",
            created_at=datetime.now(UTC),
            evidence_level="PSEUDO_OOS",
            contamination="full",
            extra={"approval_id": apv.approval_id, "parent_trial_id": tid, "actor": "agent:holdout"},
        )
        ho_tid = ledger.append(ho_rec, None, ho_rec.idempotency_key)
        assert ho_tid > tid

        # 不同幂等键再次对同一 (holdout_window_id, canonical_hash) 做 holdout.evaluate → HoldoutViolation
        ho_rec_dup = TrialRecord(
            trial_id=0,
            run_id=run["id"],
            tool="holdout.evaluate",
            window="HOLDOUT",
            canonical_hash=chash,
            expr="-ts_std(ret, 20)",
            snapshot_id=snap_id,
            split_id=split_id,
            holdout_window_id="ho:2023-01-01:2025-02-14",
            horizon=5,
            sample_every=5,
            status="ok",
            idempotency_key=f"run:another:ho:{chash}",
            created_at=datetime.now(UTC),
            evidence_level="PSEUDO_OOS",
            contamination="full",
            extra={"approval_id": apv.approval_id, "parent_trial_id": tid, "actor": "agent:holdout"},
        )
        with pytest.raises(HoldoutViolation) as exc_info:
            ledger.append(ho_rec_dup, None, ho_rec_dup.idempotency_key)
        assert exc_info.value.code == ToolErrorCode.HOLDOUT_REUSED
    finally:
        seng.dispose()


def test_i4_audit_chain_verify_and_tamper_detection(migrated_db: str) -> None:
    """I4: audit_log 哈希链 SQL + Python 双校验，以及篡改检测。"""
    eng = create_sync_engine(migrated_db, pool_size=2)
    sf = make_sync_session_factory(eng)
    try:
        with sf() as s:
            seq1 = append_audit_sync(s, actor="usr_a", action="test.1", subject="s:1", after={"k": 1})
            seq2 = append_audit_sync(s, actor="usr_b", action="test.2", subject="s:2", after={"k": 2})
            s.commit()
        assert seq1 == 1
        assert seq2 == 2

        with sf() as s:
            res = verify_audit_chain_sync(s, python_cross_check=True)
        assert res.ok
        assert res.checked_rows == 2
        assert res.head_seq == 2

        # 模拟恶意超级用户绕过 trigger 篡改第 1 行，校验必须立即检出 hash_mismatch
        with sf() as s:
            s.execute(text("ALTER TABLE ap.audit_log DISABLE TRIGGER audit_log_no_update"))
            s.execute(text("UPDATE ap.audit_log SET actor = 'evil' WHERE chain_seq = 1"))
            s.execute(text("ALTER TABLE ap.audit_log ENABLE TRIGGER audit_log_no_update"))
            s.commit()

        with sf() as s:
            broken = verify_audit_chain_sync(s, python_cross_check=False)
        assert not broken.ok
        assert any(p.chain_seq == 1 and p.problem == "hash_mismatch" for p in broken.problems)
    finally:
        eng.dispose()


@pytest.mark.asyncio
async def test_i11_i14_i16_ap_tools_role_expiry_and_cancel(test_settings: Settings) -> None:  # noqa: PLR0915
    """I11: ap_tools 禁止修改 approvals.status；I14: 过期函数；I16: 取消 run 过期审批且不投递 resume。"""
    snap_id, split_id = seed_snapshot_and_split(test_settings.database_url)
    users = await seed_users(test_settings)
    admin_p = Principal(
        user_id=users["admin"]["id"], username="admin_u", display_name="Admin", role="admin", auth_kind="jwt"
    )

    aeng = create_async_engine_ap(test_settings.database_url, pool_size=4)
    asf = make_async_session_factory(aeng)
    seng = create_sync_engine(test_settings.database_url, pool_size=2)
    ssf = make_sync_session_factory(seng)
    try:
        async with asf() as s:
            run1 = await RunsService().create_run(
                s, principal=admin_p, goal="测试 ap_tools 与审批过期流程", snapshot_id=snap_id, split_id=split_id
            )
            run2 = await RunsService().create_run(
                s, principal=admin_p, goal="测试取消 run 同步过期审批", snapshot_id=snap_id, split_id=split_id
            )
            await s.commit()

        stores = PgStores(ssf)
        ch1 = hashlib.sha256(b"factor_expire_test").hexdigest()
        ch2 = hashlib.sha256(b"factor_cancel_test").hexdigest()
        t1 = stores.ledger.append(
            TrialRecord(
                trial_id=0,
                run_id=run1["id"],
                tool="factor.evaluate",
                window="IS",
                canonical_hash=ch1,
                expr="-ts_std(ret, 10)",
                snapshot_id=snap_id,
                split_id=split_id,
                horizon=5,
                sample_every=5,
                status="ok",
                idempotency_key=f"k:{ch1}",
                created_at=datetime.now(UTC),
                p_value=0.01,
                icir=0.5,
                n_periods=50,
            ),
            None,
            f"k:{ch1}",
        )
        t2 = stores.ledger.append(
            TrialRecord(
                trial_id=0,
                run_id=run2["id"],
                tool="factor.evaluate",
                window="IS",
                canonical_hash=ch2,
                expr="-ts_std(ret, 15)",
                snapshot_id=snap_id,
                split_id=split_id,
                horizon=5,
                sample_every=5,
                status="ok",
                idempotency_key=f"k:{ch2}",
                created_at=datetime.now(UTC),
                p_value=0.01,
                icir=0.5,
                n_periods=50,
            ),
            None,
            f"k:{ch2}",
        )
        f1 = stores.factors.propose_candidates(
            run_id=run1["id"], items=[(t1, "fac_exp_test", "-ts_std(ret, 10)", ch1, "exp")]
        )[0]
        f2 = stores.factors.propose_candidates(
            run_id=run2["id"], items=[(t2, "fac_can_test", "-ts_std(ret, 15)", ch2, "can")]
        )[0]

        apv1 = stores.approvals.ensure_pending(
            run_id=run1["id"],
            gate="register",
            round=0,
            payload={
                "candidates": [
                    {"factor_id": f1.factor_id, "trial_id": t1, "canonical_hash": ch1, "candidate_key": ch1[:12]}
                ],
                "expires_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            },
        )
        apv2 = stores.approvals.ensure_pending(
            run_id=run2["id"],
            gate="register",
            round=0,
            payload={
                "candidates": [
                    {"factor_id": f2.factor_id, "trial_id": t2, "canonical_hash": ch2, "candidate_key": ch2[:12]}
                ],
            },
        )

        # I11: 切换到 ap_tools 角色验证不能更新 approvals.status，但可更新 interrupt_id
        with ssf() as s:
            has_role_row = s.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'ap_tools'")).first()
            if has_role_row is not None:
                s.execute(text("SET LOCAL ROLE ap_tools"))
                s.execute(
                    text("UPDATE ap.approvals SET interrupt_id = 'intr_1' WHERE id = :id"),
                    {"id": apv1.approval_id},
                )
                with pytest.raises(DBAPIError):
                    s.execute(
                        text("UPDATE ap.approvals SET status = 'approved' WHERE id = :id"),
                        {"id": apv1.approval_id},
                    )
                s.rollback()

        # I14: Reaper 扫描过期审批 apv1 -> expired + candidate factor rejected + 投递 research.resume
        report = await ReaperService(asf).reap_once()
        assert apv1.approval_id in report.expired_approvals
        async with asf() as s:
            a1 = (
                await s.execute(
                    text("SELECT status::text, decided_by FROM ap.approvals WHERE id = :id"), {"id": apv1.approval_id}
                )
            ).one()
            f1_st = (
                await s.execute(text("SELECT status::text FROM ap.factors WHERE id = :id"), {"id": f1.factor_id})
            ).scalar_one()
            j_res = (
                await s.execute(
                    text("SELECT status::text FROM ap.jobs WHERE unique_key = :k"),
                    {"k": f"research.resume:{apv1.approval_id}"},
                )
            ).first()
        assert a1[0] == "expired"
        assert a1[1] == "system:expiry"
        assert f1_st == "rejected"
        assert j_res is not None

        # I16: 取消 run2 -> apv2 置 expired(system:cancel, run_cancelled)、f2 置 rejected、不投递 resume
        async with asf() as s:
            cancelled = await RunsService().cancel_run(s, run_id=run2["id"], principal=admin_p)
            await s.commit()
        assert cancelled["status"] == "cancelled"
        async with asf() as s:
            a2 = (
                await s.execute(
                    text("SELECT status::text, decided_by, reason FROM ap.approvals WHERE id = :id"),
                    {"id": apv2.approval_id},
                )
            ).one()
            f2_st = (
                await s.execute(text("SELECT status::text FROM ap.factors WHERE id = :id"), {"id": f2.factor_id})
            ).scalar_one()
            j_res2 = (
                await s.execute(
                    text("SELECT 1 FROM ap.jobs WHERE unique_key = :k"), {"k": f"research.resume:{apv2.approval_id}"}
                )
            ).first()
        assert a2[0] == "expired"
        assert a2[1] == "system:cancel"
        assert a2[2] == "run_cancelled"
        assert f2_st == "rejected"
        assert j_res2 is None
    finally:
        await aeng.dispose()
        seng.dispose()


@pytest.mark.asyncio
async def test_i5_live_event_hub_pg_listen_notify(test_settings: Settings) -> None:
    """I5 实时验证：agent_events INSERT 触发器 -> Postgres NOTIFY -> EventHub LISTEN 唤醒订阅者。"""
    snap_id, split_id = seed_snapshot_and_split(test_settings.database_url)
    users = await seed_users(test_settings)
    admin_p = Principal(
        user_id=users["admin"]["id"], username="admin_u", display_name="Admin", role="admin", auth_kind="jwt"
    )
    aeng = create_async_engine_ap(test_settings.database_url, pool_size=2)
    asf = make_async_session_factory(aeng)
    seng = create_sync_engine(test_settings.database_url, pool_size=2)
    ssf = make_sync_session_factory(seng)
    hub = EventHub(test_settings.database_url)
    try:
        async with asf() as s:
            run = await RunsService().create_run(
                s, principal=admin_p, goal="测试实时 NOTIFY/LISTEN 唤醒", snapshot_id=snap_id, split_id=split_id
            )
            await s.commit()

        await hub.start()
        assert await hub.wait_ready(wait_s=5.0)

        async with hub.subscribe_run(run["id"]) as q:
            # 清空启动广播的 resync
            while not q.empty():
                q.get_nowait()
            stores = PgStores(ssf)
            stores.events.emit(run_id=run["id"], node="plan", event_type="node_start", payload={"attempt": 1})
            msg = await asyncio.wait_for(q.get(), timeout=3.0)
            assert msg["channel"] == "run_events"
            assert msg["r"] == run["id"]
            assert int(msg["i"]) >= 1
    finally:
        await hub.stop()
        await aeng.dispose()
        seng.dispose()

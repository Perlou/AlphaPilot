"""M4 核心模块离线单元测试（JWT 轮换、Argon2id、API Key、RBAC、游标、审计链、EventHub、OpenAPI）。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from alphapilot.api.app import export_openapi
from alphapilot.api.deps import parse_if_match
from alphapilot.db.audit import GENESIS_HASH, AuditRow, compute_audit_hash, verify_chain
from alphapilot.db.engine import to_psycopg_dsn, to_sqlalchemy_dsn
from alphapilot.db.event_hub import EventHub
from alphapilot.services.auth import (
    JWTKeyring,
    generate_api_key,
    has_role,
    hash_password,
    parse_api_key,
    verify_password,
)
from alphapilot.services.errors import UnauthorizedError, ValidationServiceError
from alphapilot.services.pagination import decode_cursor, encode_cursor


def test_jwt_keyring_rotation_and_expiry() -> None:
    now = datetime.now(UTC)
    old_ring = JWTKeyring("v1:secret-one-must-be-at-least-32-bytes!!")
    token_v1 = old_ring.encode({"sub": "usr_1", "exp": int((now + timedelta(minutes=5)).timestamp())})

    # 轮换至 v2 后，新 token 用 v2 签发，旧 v1 token 依然可以验签
    rotated = JWTKeyring("v2:secret-two-must-be-at-least-32-bytes!!,v1:secret-one-must-be-at-least-32-bytes!!")
    assert rotated.primary_kid == "v2"
    assert rotated.decode(token_v1)["sub"] == "usr_1"

    token_v2 = rotated.encode({"sub": "usr_2", "exp": int((now + timedelta(minutes=5)).timestamp())})
    assert rotated.decode(token_v2)["sub"] == "usr_2"

    # 过期 token 抛 UnauthorizedError
    expired = rotated.encode({"sub": "usr_3", "exp": int((now - timedelta(seconds=10)).timestamp())})
    with pytest.raises(UnauthorizedError):
        rotated.decode(expired)

    # 未知密钥签发的 token 拒绝
    other = JWTKeyring("v9:other-secret-must-be-at-least-32-bytes!")
    bad = other.encode({"sub": "usr_4", "exp": int((now + timedelta(minutes=5)).timestamp())})
    with pytest.raises(UnauthorizedError):
        rotated.decode(bad)


def test_password_hash_and_api_key_roundtrip() -> None:
    with pytest.raises(ValidationServiceError):
        hash_password("short")

    h = hash_password("StrongPass123!")
    assert verify_password("StrongPass123!", h)
    assert not verify_password("WrongPass123!", h)

    full, prefix, digest = generate_api_key()
    assert full.startswith(f"ap_{prefix}_")
    p2, d2 = parse_api_key(full)
    assert p2 == prefix
    assert d2 == digest

    with pytest.raises(UnauthorizedError):
        parse_api_key("invalid_key_format")


def test_rbac_hierarchy_and_cursor_and_if_match() -> None:
    assert has_role("admin", "admin")
    assert has_role("admin", "approver")
    assert has_role("admin", "researcher")
    assert has_role("approver", "approver")
    assert has_role("approver", "researcher")
    assert not has_role("approver", "admin")
    assert has_role("researcher", "researcher")
    assert not has_role("researcher", "approver")

    raw = encode_cursor({"id": "run_01", "t": "2026-12-13T00:00:00+00:00"})
    assert decode_cursor(raw) == {"id": "run_01", "t": "2026-12-13T00:00:00+00:00"}
    with pytest.raises(ValidationServiceError):
        decode_cursor("!!!not-valid-cursor!!!")

    assert parse_if_match(None) is None
    assert parse_if_match("3") == 3
    assert parse_if_match('"7"') == 7
    assert parse_if_match('W/"12"') == 12
    with pytest.raises(ValidationServiceError):
        parse_if_match("abc")


def test_offline_audit_chain_verify_and_tamper_detection() -> None:
    ts1 = datetime(2026, 12, 13, 12, 0, 0, 123456, tzinfo=UTC)
    ts2 = datetime(2026, 12, 13, 12, 0, 1, 654321, tzinfo=UTC)
    h1 = compute_audit_hash(
        chain_seq=1,
        ts=ts1,
        actor="usr_1",
        action="run.create",
        subject="run:1",
        before_text=None,
        after_text='{"ok": true}',
        prev_hash=GENESIS_HASH,
    )
    h2 = compute_audit_hash(
        chain_seq=2,
        ts=ts2,
        actor="usr_1",
        action="approval.decide",
        subject="approval:1",
        before_text='{"status": "pending"}',
        after_text='{"status": "approved"}',
        prev_hash=h1,
    )
    r1 = AuditRow(1, ts1, "usr_1", "run.create", "run:1", None, '{"ok": true}', GENESIS_HASH, h1)
    r2 = AuditRow(
        2, ts2, "usr_1", "approval.decide", "approval:1", '{"status": "pending"}', '{"status": "approved"}', h1, h2
    )

    ok_res = verify_chain([r1, r2])
    assert ok_res.ok
    assert ok_res.checked_rows == 2
    assert ok_res.head_seq == 2
    assert ok_res.head_hash == h2.hex()

    # 篡改第 2 行载荷 → hash_mismatch
    tampered = AuditRow(
        2, ts2, "usr_1", "approval.decide", "approval:1", '{"status": "pending"}', '{"status": "hacked"}', h1, h2
    )
    bad_hash = verify_chain([r1, tampered])
    assert not bad_hash.ok
    assert bad_hash.problems[0].problem == "hash_mismatch"

    # 缺号 → gap
    r3_hash = compute_audit_hash(
        chain_seq=3,
        ts=ts2,
        actor="usr_1",
        action="x",
        subject="s",
        before_text=None,
        after_text=None,
        prev_hash=h1,
    )
    gap_row = AuditRow(3, ts2, "usr_1", "x", "s", None, None, h1, r3_hash)
    bad_gap = verify_chain([r1, gap_row])
    assert not bad_gap.ok
    assert bad_gap.problems[0].problem == "gap"

    # 增量锚点校验从第 2 行开始应通过
    inc = verify_chain([r2], anchor_seq=2, anchor_hash=h2)
    assert inc.ok


def test_dsn_helpers_and_event_hub_dispatch() -> None:
    assert to_sqlalchemy_dsn("postgresql://ap:ap@localhost:5432/alphapilot") == (
        "postgresql+psycopg://ap:ap@localhost:5432/alphapilot"
    )
    lg_dsn = to_psycopg_dsn("postgresql+psycopg://ap:ap@localhost:5432/alphapilot", search_path="lg,public")
    assert lg_dsn.startswith("postgresql://ap:ap@localhost:5432/alphapilot?")
    assert "search_path%3Dlg%2Cpublic" in lg_dsn

    async def _run_hub() -> None:
        hub = EventHub("postgresql://ap:ap@localhost:5432/alphapilot")
        async with hub.subscribe_run("run_123") as q_run, hub.subscribe_notifications() as q_notif:
            # 连续唤醒两次，maxsize=1 应优雅合并且不阻塞
            hub.dispatch("run_events", '{"r":"run_123","i":10}')
            hub.dispatch("run_events", '{"r":"run_123","i":11}')
            hub.dispatch("notifications", '{"t":"approval.pending","id":"apv_1"}')
            msg_run = q_run.get_nowait()
            assert msg_run["r"] == "run_123"
            assert q_run.empty()
            msg_notif = q_notif.get_nowait()
            assert msg_notif["t"] == "approval.pending"

    asyncio.run(_run_hub())


def test_openapi_schema_contains_m4_endpoints() -> None:
    schema = export_openapi()
    paths = set(schema["paths"].keys())
    expected = {
        "/healthz",
        "/readyz",
        "/metrics",
        "/api/v1/auth/login",
        "/api/v1/auth/refresh",
        "/api/v1/auth/logout",
        "/api/v1/me",
        "/api/v1/me/api-keys",
        "/api/v1/runs",
        "/api/v1/runs/{run_id}",
        "/api/v1/runs/{run_id}/trials",
        "/api/v1/runs/{run_id}/report",
        "/api/v1/runs/{run_id}/cancel",
        "/api/v1/runs/{run_id}/events",
        "/api/v1/approvals",
        "/api/v1/approvals/{approval_id}",
        "/api/v1/approvals/{approval_id}/decision",
        "/api/v1/factors",
        "/api/v1/factors/{factor_id}/promote",
        "/api/v1/backtests",
        "/api/v1/llm/usage",
        "/api/v1/notifications/stream",
        "/api/v1/admin/users",
        "/api/v1/admin/jobs",
        "/api/v1/admin/settings",
        "/api/v1/admin/audit/verify",
    }
    assert expected.issubset(paths)

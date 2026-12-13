"""Postgres 16 集成测试公共夹具（I1–I16，testing-and-evals.md §6）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any, Literal

import pytest
from alembic import command as alembic_cmd
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, text

from alphapilot.core.ids import new_id
from alphapilot.core.settings import Settings
from alphapilot.db.engine import (
    create_async_engine_ap,
    create_sync_engine,
    make_async_session_factory,
    to_sqlalchemy_dsn,
)
from alphapilot.services.auth import AuthService
from alphapilot.services.checkpointer import setup_checkpointer

DEFAULT_TEST_DB_URL = "postgresql+psycopg://ap:ap@127.0.0.1:5432/alphapilot_test"


def get_test_db_url() -> str:
    return to_sqlalchemy_dsn(
        os.environ.get("AP_TEST_DATABASE_URL") or os.environ.get("AP_DATABASE_URL") or DEFAULT_TEST_DB_URL
    )


def make_alembic_cfg(db_url: str) -> AlembicConfig:
    root = Path(__file__).resolve().parents[2]
    cfg = AlembicConfig(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "src" / "alphapilot" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = get_test_db_url()
    eng = create_sync_engine(url, pool_size=2, max_overflow=0)
    try:
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        pytest.skip(f"无法连接测试 Postgres 数据库（{url}）：{exc}")
    finally:
        eng.dispose()
    return url


@pytest.fixture
def migrated_db(test_db_url: str) -> str:
    """每个集成测试函数前重建干净的 ap & lg schema 并执行 Alembic upgrade head + checkpointer setup。"""
    eng: Engine = create_sync_engine(test_db_url, pool_size=2, max_overflow=0)
    with eng.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS ap CASCADE"))
        conn.execute(text("DROP SCHEMA IF EXISTS lg CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS public.alembic_version"))
    eng.dispose()

    alembic_cmd.upgrade(make_alembic_cfg(test_db_url), "head")
    asyncio.run(setup_checkpointer(test_db_url))
    return test_db_url


@pytest.fixture
def test_settings(migrated_db: str) -> Settings:
    return Settings(
        env="test",
        database_url=migrated_db,
        offline=True,
        cookie_secure=False,
    )


def seed_snapshot_and_split(db_url: str, *, is_synthetic: bool = True) -> tuple[str, str]:
    """写入测试用 data_snapshots 与 splits（qtc09）行，返回 (snapshot_id, split_id)。"""
    snap_id = new_id("snap")
    chash = hashlib.sha256(f"test-snap:{snap_id}".encode()).hexdigest()
    biases = (
        [{"code": "synthetic_data", "severity": "warn", "detail": "测试合成数据", "affects": []}]
        if is_synthetic
        else []
    )
    eng = create_sync_engine(db_url, pool_size=2, max_overflow=0)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO ap.data_snapshots (
                      id, content_hash, universe_id, manifest_path, entries_count,
                      n_symbols, date_min, date_max, as_of, is_synthetic,
                      known_biases, quality, created_by
                    ) VALUES (
                      :id, :ch, 'course_panel_v1', :mp, 10,
                      32, :d0, :d1, :d1, :syn,
                      CAST(:biases AS jsonb), '{}'::jsonb, 'test:seed'
                    )
                    """
                ),
                {
                    "id": snap_id,
                    "ch": chash,
                    "mp": f"data/lake/snapshots/{snap_id}.json",
                    "d0": date(2018, 1, 2),
                    "d1": date(2025, 2, 28),
                    "syn": is_synthetic,
                    "biases": json.dumps(biases, ensure_ascii=False),
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO ap.splits (
                      id, is_start, is_end, embargo_days, holdout_start, holdout_end,
                      data_end, holdout_window_id, description, created_by
                    ) VALUES (
                      'qtc09', :is0, :is1, 0, :ho0, :ho1, :dend,
                      'ho:2023-01-01:2025-02-14', '测试 qtc09 切分', 'test:seed'
                    )
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "is0": date(2019, 7, 1),
                    "is1": date(2022, 12, 31),
                    "ho0": date(2023, 1, 1),
                    "ho1": date(2025, 2, 14),
                    "dend": date(2025, 2, 28),
                },
            )
    finally:
        eng.dispose()
    return snap_id, "qtc09"


async def seed_users(settings: Settings) -> dict[str, dict[str, Any]]:
    """创建 researcher / approver / admin 三个测试账号。"""
    eng = create_async_engine_ap(settings.database_url, pool_size=2)
    sf = make_async_session_factory(eng)
    auth = AuthService(settings)
    users: dict[str, dict[str, Any]] = {}
    roles: Sequence[Literal["researcher", "approver", "admin"]] = ("researcher", "approver", "admin")
    try:
        async with sf() as session:
            for role in roles:
                users[role] = await auth.create_user(
                    session,
                    username=f"{role}_u",
                    display_name=role.title(),
                    password="Password123!",
                    role=role,
                    actor="test:seed",
                )
            await session.commit()
    finally:
        await eng.dispose()
    return users

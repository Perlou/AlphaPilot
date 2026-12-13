"""SQLAlchemy 2 同步/异步引擎与会话工厂（data-model.md §0）。

默认将 Postgres 会话的 search_path 设为 `ap, public`，确保业务表与 pgcrypto/citext 扩展均可见，
同时与 LangGraph 使用的 `lg` schema 隔离。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker


def to_sqlalchemy_dsn(url: str) -> str:
    """将 postgresql:// 统一规范化为 postgresql+psycopg://（psycopg3 同步/异步共用）。"""
    if url.startswith("postgresql+psycopg://"):
        return url
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    return url


def to_psycopg_dsn(url: str, *, search_path: str | None = None) -> str:
    """将 SQLAlchemy DSN 转为原生 psycopg3 连接串，可选附加 search_path 选项。"""
    raw = url
    if raw.startswith("postgresql+psycopg://"):
        raw = "postgresql://" + raw.removeprefix("postgresql+psycopg://")
    elif raw.startswith("postgres://"):
        raw = "postgresql://" + raw.removeprefix("postgres://")
    if search_path is None:
        return raw
    parts = urlsplit(raw)
    qs = dict(parse_qsl(parts.query, keep_blank_values=True))
    qs["options"] = f"-c search_path={search_path}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs, quote_via=quote), parts.fragment))


def create_sync_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 10,
    search_path: str = "ap,public",
    echo: bool = False,
) -> Engine:
    """创建同步 SQLAlchemy 引擎（用于 Alembic、CLI、工具层同步仓储）。"""
    return create_engine(
        to_sqlalchemy_dsn(database_url),
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
        connect_args={"options": f"-c search_path={search_path}"},
        echo=echo,
    )


def create_async_engine_ap(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 10,
    search_path: str = "ap,public",
    echo: bool = False,
) -> AsyncEngine:
    """创建异步 SQLAlchemy 引擎（用于 FastAPI 与 Worker）。"""
    return create_async_engine(
        to_sqlalchemy_dsn(database_url),
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
        connect_args={"options": f"-c search_path={search_path}"},
        echo=echo,
    )


def make_sync_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def make_async_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def sync_tx(factory: sessionmaker[Session]) -> Iterator[Session]:
    """开启同步事务上下文；无异常自动 commit，异常自动 rollback。"""
    with factory() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


@asynccontextmanager
async def async_tx(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """开启异步事务上下文；无异常自动 commit，异常自动 rollback。"""
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def set_tx_vars_sync(
    session: Session,
    *,
    actor: str | None = None,
    request_id: str | None = None,
    reason: str | None = None,
    approval_id: str | None = None,
) -> None:
    """在当前同步事务中写入 ap.* 本地会话变量（供 trigger 读取）。"""
    pairs: list[tuple[str, str | None]] = [
        ("ap.actor", actor),
        ("ap.request_id", request_id),
        ("ap.reason", reason),
        ("ap.approval_id", approval_id),
    ]
    for key, val in pairs:
        if val is not None:
            session.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": val})


async def set_tx_vars_async(
    session: AsyncSession,
    *,
    actor: str | None = None,
    request_id: str | None = None,
    reason: str | None = None,
    approval_id: str | None = None,
) -> None:
    """在当前异步事务中写入 ap.* 本地会话变量（供 trigger 读取）。"""
    pairs: list[tuple[str, str | None]] = [
        ("ap.actor", actor),
        ("ap.request_id", request_id),
        ("ap.reason", reason),
        ("ap.approval_id", approval_id),
    ]
    for key, val in pairs:
        if val is not None:
            await session.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": val})


def pg_notify_sync(session: Session, channel: str, payload: str = "") -> None:
    """在当前同步事务内发送 pg_notify（随事务提交生效）。"""
    session.execute(text("SELECT pg_notify(:ch, :pl)"), {"ch": channel, "pl": payload})


async def pg_notify_async(session: AsyncSession, channel: str, payload: str = "") -> None:
    """在当前异步事务内发送 pg_notify（随事务提交生效）。"""
    await session.execute(text("SELECT pg_notify(:ch, :pl)"), {"ch": channel, "pl": payload})


def check_db_sync(engine: Engine) -> dict[str, Any]:
    """同步健康检查：返回当前数据库版本与时间戳。"""
    with engine.connect() as conn:
        row = conn.execute(text("SELECT current_database(), current_user, now()")).one()
        return {"database": str(row[0]), "user": str(row[1]), "now": row[2].isoformat()}


async def check_db_async(engine: AsyncEngine) -> dict[str, Any]:
    """异步健康检查：供 /readyz 调用。"""
    async with engine.connect() as conn:
        row = (await conn.execute(text("SELECT current_database(), current_user, now()"))).one()
        return {"database": str(row[0]), "user": str(row[1]), "now": row[2].isoformat()}

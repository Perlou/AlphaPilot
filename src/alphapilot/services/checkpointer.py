"""LangGraph AsyncPostgresSaver 管理（置于 services 层以遵守 R8，表落在 lg schema；data-model.md §8）。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from alphapilot.db.engine import to_psycopg_dsn


async def setup_checkpointer(database_url: str) -> None:
    """幂等初始化 `lg` schema 下的 LangGraph checkpoint 表（`ap db setup-checkpointer`）。"""
    dsn = to_psycopg_dsn(database_url, search_path="lg,public")
    async with AsyncConnectionPool(
        conninfo=dsn,
        min_size=1,
        max_size=2,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    ) as pool:
        await pool.open(wait=True)
        async with pool.connection() as conn:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS lg")
        saver = AsyncPostgresSaver(pool)  # type: ignore[arg-type]
        await saver.setup()


@asynccontextmanager
async def open_async_checkpointer(
    database_url: str,
    *,
    min_size: int = 1,
    max_size: int = 6,
) -> AsyncIterator[AsyncPostgresSaver]:
    """打开绑定至 `lg` schema 的 AsyncPostgresSaver 连接池上下文（供 Worker 使用）。"""
    dsn = to_psycopg_dsn(database_url, search_path="lg,public")
    async with AsyncConnectionPool(
        conninfo=dsn,
        min_size=min_size,
        max_size=max_size,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    ) as pool:
        await pool.open(wait=True)
        saver = AsyncPostgresSaver(pool)  # type: ignore[arg-type]
        yield saver

"""Alembic 迁移环境（data-model.md §8 & §10）。

关键约束：
- 只管理 `ap` schema；通过 `include_schemas=False` 与 `include_object` 显式排除 `lg` schema，
  避免 autogenerate 误删 LangGraph AsyncPostgresSaver 自管的 checkpoint 表。
- `alembic_version` 放在 `public`（或默认）schema，确保 downgrade 清空 `ap` schema 时不丢失版本记录。
"""

from __future__ import annotations

from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy import engine_from_config, pool

from alphapilot.core.settings import get_settings
from alphapilot.db.engine import to_sqlalchemy_dsn
from alphapilot.db.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_url() -> str:
    override = config.get_main_option("sqlalchemy.url")
    # 若调用方（如 CLI 或集成测试）显式设置了 URL，则优先采用；否则回落到 Settings
    if override and override != "postgresql+psycopg://ap:ap@localhost:5432/alphapilot":
        return to_sqlalchemy_dsn(override)
    return to_sqlalchemy_dsn(get_settings().database_url)


def include_object(
    obj: Any,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: Any,
) -> bool:
    """排除 LangGraph 的 lg schema 与非业务对象。"""
    _ = (name, reflected, compare_to)
    schema = getattr(obj, "schema", None)
    if schema == "lg":
        return False
    return not (type_ == "table" and schema not in (None, "ap"))


def run_migrations_offline() -> None:
    url = _resolve_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        include_schemas=False,
        include_object=include_object,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = _resolve_url()
    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=False,
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

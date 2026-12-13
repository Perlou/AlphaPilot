"""初始化 AlphaPilot 完整数据库结构（ap / lg schema、全部表、触发器、审计链与角色权限）。

Revision ID: 20261213_0001
Revises:
Create Date: 2026-12-13 22:00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "20261213_0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "0001_initial.sql"


def upgrade() -> None:
    sql_text = _SQL_FILE.read_text(encoding="utf-8")
    op.execute(sql_text)


def downgrade() -> None:
    op.execute("DROP SCHEMA IF EXISTS ap CASCADE;")

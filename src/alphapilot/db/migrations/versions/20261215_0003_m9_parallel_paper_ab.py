"""M9 多策略版本并行模拟盘 A/B 对比迁移（paper_accounts.pin_strategy_version & paper_ab_experiments）。

Revision ID: 20261215_0003
Revises: 20261214_0002
Create Date: 2026-12-15 13:30:00
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "20261215_0003"
down_revision: str | Sequence[str] | None = "20261214_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "0003_m9_parallel_paper_ab.sql"


def upgrade() -> None:
    sql_text = _SQL_FILE.read_text(encoding="utf-8")
    op.execute(sql_text)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ap.paper_ab_experiments CASCADE;")
    op.execute("ALTER TABLE ap.paper_accounts DROP COLUMN IF EXISTS pin_strategy_version;")

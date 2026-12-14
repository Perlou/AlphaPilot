"""M8 另类数据表结构迁移（ap.alt_documents / ap.alt_chunks / ap.alt_sentiment_scores）。

Revision ID: 20261214_0002
Revises: 20261213_0001
Create Date: 2026-12-14 12:20:00
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "20261214_0002"
down_revision: str | Sequence[str] | None = "20261213_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "0002_m8_altdata.sql"


def upgrade() -> None:
    sql_text = _SQL_FILE.read_text(encoding="utf-8")
    op.execute(sql_text)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ap.alt_sentiment_scores CASCADE;")
    op.execute("DROP TABLE IF EXISTS ap.alt_chunks CASCADE;")
    op.execute("DROP TABLE IF EXISTS ap.alt_documents CASCADE;")

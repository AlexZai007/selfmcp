"""Procrastinate job queue schema (vendored SQL, pinned to procrastinate 3.12.0).

Revision ID: 0002_procrastinate
Revises: 0001_m1_schema
Create Date: 2026-12-03

Upgrading procrastinate = add a new revision that applies its shipped migration SQL
files (procrastinate/sql/migrations/) between the old and new version.
"""

from collections.abc import Sequence
from pathlib import Path

from selfmcp_core.db.migrate import exec_raw

revision: str = "0002_procrastinate"
down_revision: str | None = "0001_m1_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "procrastinate_3.12.0.sql"


def upgrade() -> None:
    exec_raw(SQL_FILE.read_text(encoding="utf-8"))


def downgrade() -> None:
    raise NotImplementedError("expand-only migrations: restore from backup instead")

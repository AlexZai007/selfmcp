"""M6: update, backup and statistics history (ADR 0074).

Revision ID: 0010_m6_ops_history
Revises: 0009_m5_tool_call_write_key
Create Date: 2026-12-04

New tables ``update_run`` (finished updates, panel history), ``backup_run`` (restic
backup/check/forget/restore runs) and ``stats_report`` (one statistics payload per day,
stored verbatim). Maintenance mode is a ``settings`` row, so no table for it.

Expand-only (ARCH §1.1, O25): three new tables, nothing existing changes. No downgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010_m6_ops_history"
down_revision: str | None = "0009_m5_tool_call_write_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "update_run",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("from_version", sa.Text(), nullable=False),
        sa.Column("to_version", sa.Text(), nullable=False),
        sa.Column("to_seq", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("failed_phase", sa.Text(), nullable=True),
        sa.Column("error_scrubbed", sa.Text(), nullable=True),
        sa.Column("steps_json", postgresql.JSONB(astext_type=sa.Text()),
                  server_default="[]", nullable=False),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("finished_at", TS, nullable=False),
    )
    op.create_index("ix_update_run_started_at", "update_run", ["started_at"])
    op.create_table(
        "backup_run",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default="running", nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=True),
        sa.Column("bytes_added", sa.BigInteger(), nullable=True),
        sa.Column("sources", postgresql.ARRAY(sa.Text()), server_default="{}",
                  nullable=False),
        sa.Column("error_scrubbed", sa.Text(), nullable=True),
        sa.Column("started_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", TS, nullable=True),
    )
    op.create_index("ix_backup_run_kind_started_at", "backup_run", ["kind", "started_at"])
    op.create_table(
        "stats_report",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("sent_at", TS, nullable=True),
    )


def downgrade() -> None:
    raise NotImplementedError("expand-only (ARCH §1.1): no downgrade")

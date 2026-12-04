"""M5: idempotent call-log writes (ADR 0073 #5).

Revision ID: 0009_m5_tool_call_write_key
Revises: 0008_m4_catalog_holds
Create Date: 2026-12-04

New column ``tool_call.write_key`` (a UUID the call-log writer gives each row once, when
it is recorded) and a unique index on ``(ts, write_key)`` (a unique index on a partitioned
table must hold the partition key). The writer inserts with ``ON CONFLICT DO NOTHING`` on
it, so a batch that is re-queued after Postgres already committed it is not written twice.

Expand-only (ARCH §1.1, O25): nullable, existing rows untouched (NULLs never conflict,
so rows written before this revision, duplicates included, stay as they are). No downgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_m5_tool_call_write_key"
down_revision: str | None = "0008_m4_catalog_holds"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tool_call", sa.Column("write_key", sa.UUID(), nullable=True))
    op.create_index("ux_tool_call_ts_write_key", "tool_call", ["ts", "write_key"],
                    unique=True)


def downgrade() -> None:
    raise NotImplementedError("expand-only (ARCH §1.1): no downgrade")

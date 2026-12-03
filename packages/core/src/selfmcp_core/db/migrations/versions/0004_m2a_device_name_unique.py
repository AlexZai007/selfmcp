"""M2a integration: one live device name per principal (ADR 0026 #registry, ADR 0030).

Expand-only: a partial unique index on ``device (principal_id, lower(name))`` for rows that
are not revoked. Replaces the per-principal advisory lock as the guarantee; the lock stays
as a friendlier error path.

Revision ID: 0004_m2a_device_name_unique
Revises: 0003_m2a_identity_connectors
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0004_m2a_device_name_unique"
down_revision: str | None = "0003_m2a_identity_connectors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ux_device_principal_name",
        "device",
        ["principal_id", sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    raise NotImplementedError("expand-only migrations: restore from backup instead")

"""M4: catalog hold detail (ADR 0058 #5).

Revision ID: 0008_m4_catalog_holds
Revises: 0007_m4_catalog_content
Create Date: 2026-12-04

New columns: ``tool_catalog.hold_reason`` (core-written rule names / "definition changed")
and ``tool_catalog.held_previous`` (``{description, def_hash}`` the owner had accepted
before a ``changed`` hold), for the release screen.

Expand-only (ARCH §1.1, O25): both nullable, existing rows untouched. No downgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_m4_catalog_holds"
down_revision: str | None = "0007_m4_catalog_content"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tool_catalog", sa.Column("hold_reason", sa.Text(), nullable=True))
    op.add_column("tool_catalog", sa.Column("held_previous",
                                            postgresql.JSONB(astext_type=sa.Text()),
                                            nullable=True))


def downgrade() -> None:
    raise NotImplementedError("expand-only (ARCH §1.1): no downgrade")

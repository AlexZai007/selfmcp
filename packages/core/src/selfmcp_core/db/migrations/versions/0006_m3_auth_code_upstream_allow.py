"""M3: the consent page's upstream allow-list travels with the authorization code (ADR 0041).

Revision ID: 0006_m3_auth_code_upstream_allow
Revises: 0005_m3_vault_approvals_panel
Create Date: 2026-12-03

New column ``auth_code.upstream_allow`` (NULL = every upstream), copied to
``client_connection.upstream_allow`` when the code is exchanged. Expand-only (ARCH §1.1).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_m3_auth_code_upstream_allow"
down_revision: str | None = "0005_m3_vault_approvals_panel"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("auth_code", sa.Column("upstream_allow", postgresql.ARRAY(sa.Text()),
                                         nullable=True))


def downgrade() -> None:
    raise NotImplementedError("expand-only in alpha: downgrade is not supported")

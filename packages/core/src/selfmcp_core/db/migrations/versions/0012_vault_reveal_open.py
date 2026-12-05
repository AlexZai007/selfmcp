"""Owner-configurable approvals: ``vault_meta.reveal_open`` (ADR 0096).

Revision ID: 0012_vault_reveal_open
Revises: 0011_m7_spaces
Create Date: 2026-12-05

vaultd shows a value without a per-value approval while this is on and the vault is
unlocked. Default on (owner decision 2026-12-05); turning it back on after it was off
needs the vault password or a ``vault.policy`` approval, checked by vaultd.

Expand-only (ARCH §1.1, O25): one column with a server default. No downgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_vault_reveal_open"
down_revision: str | None = "0011_m7_spaces"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("vault_meta", sa.Column("reveal_open", sa.Boolean(),
                                          server_default="true", nullable=False))


def downgrade() -> None:
    raise NotImplementedError("expand-only migration (ARCH §1.1)")

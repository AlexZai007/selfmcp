"""M7: spaces, guest share links, shared thread, provenance, guest login (ADR 0088).

Revision ID: 0011_m7_spaces
Revises: 0010_m6_ops_history
Create Date: 2026-12-04

New tables ``space``, ``space_item``, ``share_link`` (token stored as SHA-256 only),
``guest`` (one row per link and verified address, or the link's anonymous guest),
``space_message`` (the thread), ``note_provenance`` (paths a guest wrote, until the owner
clears them), ``guest_login`` (one-time-code flows) and ``guest_token`` (guest access and
refresh tokens: a table of their own, so no owner token row can ever be a guest token).
New nullable columns: ``tool_call.space_id``, ``tool_call.link_id``, ``file.space_id``,
``outbox.link_id``, ``job.principal_id``.

Expand-only (ARCH §1.1, O25): new tables and nullable columns; the unique indexes are on
the new, empty tables. No downgrade.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_m7_spaces"
down_revision: str | None = "0010_m6_ops_history"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)
JSONB = postgresql.JSONB(astext_type=sa.Text())


def _now() -> sa.Column[Any]:
    return sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    op.create_table(
        "space",
        sa.Column("id", sa.UUID(), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("conventions", sa.Text(), server_default="", nullable=False),
        sa.Column("who_is_who", sa.Text(), server_default="", nullable=False),
        sa.Column("fed_group_id", sa.UUID(), nullable=True),
        _now(),
        sa.Column("archived_at", TS, nullable=True),
    )
    op.create_table(
        "space_item",
        sa.Column("id", sa.UUID(), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("space_id", sa.UUID(), sa.ForeignKey("space.id"), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("ref", sa.Text(), nullable=False),
        _now(),
    )
    op.create_index("ux_space_item_space_kind_ref", "space_item",
                    ["space_id", "kind", "ref"], unique=True)  # expand-only: reviewed
    op.create_table(
        "share_link",
        sa.Column("id", sa.UUID(), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("space_id", sa.UUID(), sa.ForeignKey("space.id"), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("perms_json", JSONB, server_default="{}", nullable=False),
        sa.Column("require_login", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("allowed_emails", postgresql.ARRAY(sa.Text()), server_default="{}",
                  nullable=False),
        sa.Column("created_by", sa.Text(), server_default="owner", nullable=False),
        _now(),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("revoked_at", TS, nullable=True),
        sa.Column("revoked_by", sa.Text(), nullable=True),
        sa.Column("rotated_at", TS, nullable=True),
        sa.Column("last_used_at", TS, nullable=True),
        sa.Column("last_network", sa.Text(), nullable=True),
    )
    op.create_index("ux_share_link_token_hash", "share_link", ["token_hash"],
                    unique=True)  # expand-only: reviewed
    op.create_index("ix_share_link_space_id", "share_link", ["space_id"])
    op.create_table(
        "guest",
        sa.Column("id", sa.UUID(), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("link_id", sa.UUID(), sa.ForeignKey("share_link.id"), nullable=False),
        sa.Column("email_hash", sa.Text(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("verified", sa.Boolean(), server_default="false", nullable=False),
        _now(),
        sa.Column("last_seen_at", TS, nullable=True),
    )
    op.create_index("ux_guest_link_email_hash", "guest", ["link_id", "email_hash"],
                    unique=True)  # expand-only: reviewed
    op.create_table(
        "space_message",
        sa.Column("id", sa.UUID(), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("space_id", sa.UUID(), sa.ForeignKey("space.id"), nullable=False),
        sa.Column("author_kind", sa.Text(), nullable=False),
        sa.Column("author_id", sa.Text(), nullable=False),
        sa.Column("author_label", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("mentions", postgresql.ARRAY(sa.Text()), server_default="{}",
                  nullable=False),
        sa.Column("task_state", sa.Text(), nullable=True),
        sa.Column("link_id", sa.UUID(), nullable=True),
        sa.Column("call_id", sa.Text(), nullable=True),
        _now(),
    )
    op.create_index("ix_space_message_space_created", "space_message",
                    ["space_id", "created_at"])
    op.create_table(
        "note_provenance",
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("space_id", sa.UUID(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("first_commit", sa.Text(), nullable=False),
        sa.Column("last_commit", sa.Text(), nullable=False),
        _now(),
        sa.Column("updated_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("cleared_at", TS, nullable=True),
        sa.Column("cleared_by", sa.Text(), nullable=True),
    )
    op.create_table(
        "guest_login",
        sa.Column("id", sa.UUID(), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("link_id", sa.UUID(), sa.ForeignKey("share_link.id"), nullable=False),
        sa.Column("email_hash", sa.Text(), nullable=False),
        sa.Column("code_hash", sa.LargeBinary(), nullable=False),
        sa.Column("browser_hash", sa.LargeBinary(), nullable=False),
        sa.Column("state_hash", sa.LargeBinary(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("ip", sa.Text(), nullable=True),
        _now(),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("used_at", TS, nullable=True),
    )
    op.create_index("ix_guest_login_link_created", "guest_login", ["link_id", "created_at"])
    op.create_table(
        "guest_token",
        sa.Column("hash", sa.LargeBinary(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),  # access|refresh
        sa.Column("link_id", sa.UUID(), sa.ForeignKey("share_link.id"), nullable=False),
        sa.Column("guest_id", sa.UUID(), sa.ForeignKey("guest.id"), nullable=False),
        sa.Column("family_id", sa.UUID(), nullable=False),
        _now(),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("used_at", TS, nullable=True),
        sa.Column("revoked_at", TS, nullable=True),
    )
    op.create_index("ix_guest_token_link_id", "guest_token", ["link_id"])
    op.add_column("tool_call", sa.Column("space_id", sa.UUID(), nullable=True))
    op.add_column("tool_call", sa.Column("link_id", sa.UUID(), nullable=True))
    op.add_column("file", sa.Column("space_id", sa.UUID(), nullable=True))
    op.add_column("outbox", sa.Column("link_id", sa.UUID(), nullable=True))
    op.add_column("job", sa.Column("principal_id", sa.Text(), nullable=True))


def downgrade() -> None:
    raise NotImplementedError("expand-only (ARCH §1.1): no downgrade")

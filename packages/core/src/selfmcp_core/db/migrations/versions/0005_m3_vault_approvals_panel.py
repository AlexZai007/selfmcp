"""M3: vault, passkeys, approvals, real outbox columns, panel sessions, Inbox (ADR 0040).

Revision ID: 0005_m3_vault_approvals_panel
Revises: 0004_m2a_device_name_unique
Create Date: 2026-12-03

New tables: ``vault_meta`` (single row), ``vault_item``, ``vault_blob``, ``vault_slot``
(vaultd's own, ARCH §6), ``passkey``, ``approval`` (single-use challenges, ARCH §7.1),
``panel_session``, ``inbox_item`` (upstream questions + notices; replaces the
``settings`` rows of ADR 0036), ``push_subscription``, ``upstream_oauth_state``,
``connection_network`` (IMP-9). New columns: ``outbox`` (instance, principal, approval,
notices, attempts), ``tool_catalog.sensitive_output``, ``client_connection.{taint_reason,
preset}``.

Expand-only in alpha (ARCH §1.1, O25): add tables/columns/indexes; never drop or
rewrite existing data. Downgrade is intentionally not supported.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_m3_vault_approvals_panel"
down_revision: str | None = "0004_m2a_device_name_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "approval",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("field", sa.Text(), nullable=True),
        sa.Column("draft_id", sa.Text(), nullable=True),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("challenge", sa.LargeBinary(), nullable=False),
        sa.Column("methods", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("method", sa.Text(), nullable=True),
        sa.Column("credential_id", sa.LargeBinary(), nullable=True),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ip", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approval")),
    )
    op.create_index("ix_approval_action_target", "approval", ["action", "target"], unique=False)
    op.create_index("ix_approval_expires_at", "approval", ["expires_at"], unique=False)
    op.create_table(
        "vault_item",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("class", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("tags", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("field_names", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column(
            "bound_upstreams", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column("wrapped_key", sa.LargeBinary(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("origin", sa.Text(), server_default="manual", nullable=False),
        sa.Column("core_created", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("trashed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vault_item")),
    )
    op.create_index(
        "ix_vault_item_bound_upstreams",
        "vault_item",
        ["bound_upstreams"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index("ix_vault_item_class_type", "vault_item", ["class", "type"], unique=False)
    op.create_table(
        "vault_meta",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column(
            "kdf_params",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("wrapped_vk", sa.LargeBinary(), nullable=True),
        sa.Column("wrapped_vk_recovery", sa.LargeBinary(), nullable=True),
        sa.Column("wrapped_sk", sa.LargeBinary(), nullable=True),
        sa.Column("passkey_pin", sa.LargeBinary(), nullable=True),
        sa.Column("totp_sealed", sa.LargeBinary(), nullable=True),
        sa.Column("relock_after_s", sa.Integer(), server_default="604800", nullable=False),
        sa.Column("max_unlock_s", sa.Integer(), server_default="2592000", nullable=False),
        sa.Column("unlocked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_activity", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_reason", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_vault_meta_single_row")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vault_meta")),
    )
    op.create_table(
        "panel_session",
        sa.Column("id_hash", sa.LargeBinary(), nullable=False),
        sa.Column("owner_id", sa.UUID(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("csrf_secret", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fresh_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ip", sa.Text(), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["owner.id"], name=op.f("fk_panel_session_owner_id_owner")
        ),
        sa.PrimaryKeyConstraint("id_hash", name=op.f("pk_panel_session")),
    )
    op.create_index("ix_panel_session_expires_at", "panel_session", ["expires_at"], unique=False)
    op.create_index(op.f("ix_panel_session_owner_id"), "panel_session", ["owner_id"], unique=False)
    op.create_table(
        "passkey",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("owner_id", sa.UUID(), nullable=False),
        sa.Column("credential_id", sa.LargeBinary(), nullable=False),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("transports", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("aaguid", sa.Text(), nullable=True),
        sa.Column("backup_eligible", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("backup_state", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("prf_salt", sa.LargeBinary(), nullable=True),
        sa.Column("prf_wrapped_vk", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["owner_id"], ["owner.id"], name=op.f("fk_passkey_owner_id_owner")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_passkey")),
        sa.UniqueConstraint("credential_id", name=op.f("uq_passkey_credential_id")),
    )
    op.create_index(op.f("ix_passkey_owner_id"), "passkey", ["owner_id"], unique=False)
    op.create_table(
        "push_subscription",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("owner_id", sa.UUID(), nullable=False),
        sa.Column("endpoint", sa.Text(), nullable=False),
        sa.Column("keys_sealed", sa.LargeBinary(), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("previews", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["owner.id"], name=op.f("fk_push_subscription_owner_id_owner")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_push_subscription")),
        sa.UniqueConstraint("endpoint", name=op.f("uq_push_subscription_endpoint")),
    )
    op.create_index(
        op.f("ix_push_subscription_owner_id"), "push_subscription", ["owner_id"], unique=False
    )
    op.create_table(
        "vault_blob",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Text(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("last", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["item_id"], ["vault_item.id"], name=op.f("fk_vault_blob_item_id_vault_item")
        ),
        sa.PrimaryKeyConstraint("id", "seq", name=op.f("pk_vault_blob")),
    )
    op.create_index(op.f("ix_vault_blob_item_id"), "vault_blob", ["item_id"], unique=False)
    op.create_table(
        "vault_slot",
        sa.Column("upstream_id", sa.Text(), nullable=False),
        sa.Column("slot", sa.Text(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("item_id", sa.Text(), nullable=True),
        sa.Column("field", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["item_id"], ["vault_item.id"], name=op.f("fk_vault_slot_item_id_vault_item")
        ),
        sa.PrimaryKeyConstraint("upstream_id", "slot", name=op.f("pk_vault_slot")),
    )
    op.create_index("ix_vault_slot_item_id", "vault_slot", ["item_id"], unique=False)
    op.create_table(
        "connection_network",
        sa.Column("connection_id", sa.UUID(), nullable=False),
        sa.Column("network", sa.Text(), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["client_connection.id"],
            name=op.f("fk_connection_network_connection_id_client_connection"),
        ),
        sa.PrimaryKeyConstraint("connection_id", "network", name=op.f("pk_connection_network")),
    )
    op.create_table(
        "inbox_item",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("upstream_id", sa.Text(), nullable=True),
        sa.Column("principal_id", sa.Text(), server_default="owner", nullable=False),
        sa.Column("connection_id", sa.UUID(), nullable=True),
        sa.Column(
            "body_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("answer_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("dedupe_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_via", sa.Text(), nullable=True),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["upstream_id"], ["upstream.id"], name=op.f("fk_inbox_item_upstream_id_upstream")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inbox_item")),
    )
    op.create_index(
        "ix_inbox_item_status_created_at", "inbox_item", ["status", "created_at"], unique=False
    )
    op.create_index("ix_inbox_item_upstream_id", "inbox_item", ["upstream_id"], unique=False)
    op.create_index(
        "ux_inbox_item_dedupe_pending",
        "inbox_item",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("status = 'pending' AND dedupe_key IS NOT NULL"),
    )
    op.create_table(
        "upstream_oauth_state",
        sa.Column("state_hash", sa.LargeBinary(), nullable=False),
        sa.Column("upstream_id", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("panel_session_hash", sa.LargeBinary(), nullable=True),
        sa.Column("verifier_sealed", sa.LargeBinary(), nullable=False),
        sa.Column("issuer", sa.Text(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["upstream_id"],
            ["upstream.id"],
            name=op.f("fk_upstream_oauth_state_upstream_id_upstream"),
        ),
        sa.PrimaryKeyConstraint("state_hash", name=op.f("pk_upstream_oauth_state")),
    )
    op.create_index(
        "ix_upstream_oauth_state_expires_at", "upstream_oauth_state", ["expires_at"], unique=False
    )
    op.create_index(
        op.f("ix_upstream_oauth_state_upstream_id"),
        "upstream_oauth_state",
        ["upstream_id"],
        unique=False,
    )
    op.add_column("client_connection", sa.Column("taint_reason", sa.Text(), nullable=True))
    op.add_column("client_connection", sa.Column("preset", sa.Text(), nullable=True))
    op.add_column("outbox", sa.Column("upstream_id", sa.Text(), nullable=True))
    op.add_column(
        "outbox", sa.Column("principal_id", sa.Text(), server_default="owner", nullable=False)
    )
    op.add_column("outbox", sa.Column("exposed_name", sa.Text(), nullable=True))
    op.add_column("outbox", sa.Column("def_hash", sa.Text(), nullable=True))
    op.add_column("outbox", sa.Column("title", sa.Text(), nullable=True))
    op.add_column(
        "outbox", sa.Column("key_id", sa.Text(), server_default="outbox.key", nullable=False)
    )
    op.add_column(
        "outbox", sa.Column("tainted", sa.Boolean(), server_default="false", nullable=False)
    )
    op.add_column("outbox", sa.Column("approval_id", sa.Text(), nullable=True))
    op.add_column("outbox", sa.Column("approval_method", sa.Text(), nullable=True))
    op.add_column("outbox", sa.Column("attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("outbox", sa.Column("sending_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("outbox", sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "outbox", sa.Column("expiring_notified_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "outbox", sa.Column("expired_notified_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "tool_catalog",
        sa.Column("sensitive_output", sa.Boolean(), server_default="false", nullable=False),
    )


def downgrade() -> None:
    raise NotImplementedError("expand-only migrations: restore from backup instead")

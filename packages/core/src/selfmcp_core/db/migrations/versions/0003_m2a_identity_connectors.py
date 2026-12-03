"""M2a: devices, connector vs instance, events, notification rules (WS-C0).

Revision ID: 0003_m2a_identity_connectors
Revises: 0002_procrastinate
Create Date: 2026-12-03

Fix F8 (principal_id/client_verified on client_connection and tool_call; device,
device_fact), ADR 0020 #5 (connector table, upstream.connector_id = instance -> connector),
#22 (notification_rule bound to upstream_id + event_type), #23 (connector_event with
size_bytes for the core caps). No FK from client_connection.device_id / tool_call.device_id
to device: M1 rows predate the table.

Expand-only in alpha (ARCH §1.1, O25): add tables/columns/indexes; never drop or
rewrite existing data. Downgrade is intentionally not supported.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_m2a_identity_connectors"
down_revision: str | None = "0002_procrastinate"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "connector",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("trust", sa.Text(), nullable=False),
        sa.Column("source_kind", sa.Text(), nullable=False),
        sa.Column("catalog_id", sa.Text(), nullable=True),
        sa.Column("manifest_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("manifest_hash", sa.Text(), nullable=False),
        sa.Column("artifact_digest", sa.Text(), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector")),
    )
    op.create_table(
        "connector_audit",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "ts", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("connector_id", sa.Text(), nullable=True),
        sa.Column("upstream_id", sa.Text(), nullable=True),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column(
            "detail_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_audit")),
    )
    op.create_index("ix_connector_audit_ts", "connector_audit", ["ts"], unique=False)
    op.create_table(
        "device",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("os", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("approved_by", sa.Text(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device")),
    )
    op.create_index("ix_device_principal_id", "device", ["principal_id"], unique=False)
    op.create_table(
        "connector_source",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("connector_id", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["connector.id"],
            name=op.f("fk_connector_source_connector_id_connector"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_source")),
    )
    op.create_index(
        op.f("ix_connector_source_connector_id"), "connector_source", ["connector_id"], unique=False
    )
    op.create_table(
        "connector_update",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("connector_id", sa.Text(), nullable=False),
        sa.Column("from_digest", sa.Text(), nullable=True),
        sa.Column("to_digest", sa.Text(), nullable=False),
        sa.Column(
            "diff_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["connector.id"],
            name=op.f("fk_connector_update_connector_id_connector"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_update")),
    )
    op.create_index(
        op.f("ix_connector_update_connector_id"), "connector_update", ["connector_id"], unique=False
    )
    op.create_table(
        "device_fact",
        sa.Column("device_id", sa.UUID(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["device_id"], ["device.id"], name=op.f("fk_device_fact_device_id_device")
        ),
        sa.PrimaryKeyConstraint("device_id", "key", "value", name=op.f("pk_device_fact")),
    )
    op.create_table(
        "connector_event",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("upstream_id", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column(
            "ts", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("data_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("data_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("size_bytes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("sensitive", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["upstream_id"], ["upstream.id"], name=op.f("fk_connector_event_upstream_id_upstream")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_event")),
    )
    op.create_index(
        "ix_connector_event_expires_at", "connector_event", ["expires_at"], unique=False
    )
    op.create_index("ix_connector_event_type_ts", "connector_event", ["type", "ts"], unique=False)
    op.create_index(
        "ix_connector_event_upstream_id_ts", "connector_event", ["upstream_id", "ts"], unique=False
    )
    op.create_table(
        "notification_rule",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("upstream_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column(
            "filter_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("sinks", postgresql.ARRAY(sa.Text()), server_default="{log}", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["upstream_id"], ["upstream.id"], name=op.f("fk_notification_rule_upstream_id_upstream")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification_rule")),
    )
    op.create_index(
        "ix_notification_rule_upstream_id_event_type",
        "notification_rule",
        ["upstream_id", "event_type"],
        unique=False,
    )
    op.add_column(
        "client_connection",
        sa.Column("principal_id", sa.Text(), server_default="owner", nullable=False),
    )
    op.add_column(
        "client_connection",
        sa.Column("client_verified", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("tool_call", sa.Column("principal_id", sa.Text(), nullable=True))
    op.add_column(
        "tool_call",
        sa.Column("client_verified", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("upstream", sa.Column("connector_id", sa.Text(), nullable=True))
    op.add_column("upstream", sa.Column("title", sa.Text(), nullable=True))
    op.add_column("upstream", sa.Column("run_mode", sa.Text(), nullable=True))
    op.add_column(
        "upstream",
        sa.Column("notify_enabled", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column(
        "upstream",
        sa.Column("notify_previews", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("upstream", sa.Column("account_label", sa.Text(), nullable=True))
    op.create_index(op.f("ix_upstream_connector_id"), "upstream", ["connector_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_upstream_connector_id_connector"),
        "upstream",
        "connector",
        ["connector_id"],
        ["id"],
    )


def downgrade() -> None:
    raise NotImplementedError("expand-only migrations: restore from backup instead")

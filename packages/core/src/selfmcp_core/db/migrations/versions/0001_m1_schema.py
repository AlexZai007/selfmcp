"""M1 schema: every M1 table (PLAN M1 WS0).

Revision ID: 0001_m1_schema
Revises:
Create Date: 2026-12-03

Expand-only in alpha (ARCH §1.1, O25): add tables/columns/indexes; never drop or
rewrite existing data. Downgrade is intentionally not supported.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from selfmcp_core.db.migrate import exec_raw
from selfmcp_core.db.types import Vector

revision: str = "0001_m1_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "auth_event",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "ts", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("ip", sa.Text(), nullable=True),
        sa.Column("client_id", sa.Text(), nullable=True),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("detail_scrubbed", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auth_event")),
    )
    op.create_index("ix_auth_event_ts", "auth_event", ["ts"], unique=False)
    op.create_table(
        "catalog_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("version", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("capability_map", sa.Text(), server_default="", nullable=False),
        sa.Column("pins_published_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_catalog_state")),
    )
    op.create_table(
        "job",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("call_id", sa.Text(), nullable=False),
        sa.Column("exposed_name", sa.Text(), nullable=False),
        sa.Column("client_connection_id", sa.UUID(), nullable=True),
        sa.Column("status", sa.Text(), server_default="running", nullable=False),
        sa.Column("result_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("result_ref", sa.Text(), nullable=True),
        sa.Column("error_scrubbed", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job")),
    )
    op.create_index("ix_job_expires_at", "job", ["expires_at"], unique=False)
    op.create_table(
        "note_chunk",
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("chunk_no", sa.Integer(), nullable=False),
        sa.Column("heading", sa.Text(), server_default="", nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("tsv", postgresql.TSVECTOR(), nullable=True),
        sa.Column("embedding", Vector(), nullable=True),
        sa.Column("mtime", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sha", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("path", "chunk_no", name=op.f("pk_note_chunk")),
    )
    op.create_index(
        "ix_note_chunk_tsv", "note_chunk", ["tsv"], unique=False, postgresql_using="gin"
    )
    op.create_table(
        "oauth_client",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("verified", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_oauth_client")),
        sa.UniqueConstraint("client_id", name=op.f("uq_oauth_client_client_id")),
    )
    op.create_table(
        "owner",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("login", sa.Text(), nullable=False),
        sa.Column("pw_hash", sa.Text(), nullable=False),
        sa.Column("pw_mode", sa.Text(), server_default="simple", nullable=False),
        sa.Column("totp_secret_enc", sa.LargeBinary(), nullable=True),
        sa.Column(
            "recovery_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="[]",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_owner")),
        sa.UniqueConstraint("login", name=op.f("uq_owner_login")),
    )
    op.create_table(
        "settings",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_settings")),
    )
    op.create_table(
        "tool_call",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column(
            "ts", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("call_id", sa.Text(), nullable=False),
        sa.Column("client_connection_id", sa.UUID(), nullable=True),
        sa.Column("client_family", sa.Text(), nullable=False),
        sa.Column("client_mode", sa.Text(), nullable=False),
        sa.Column("protocol_version", sa.Text(), nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("upstream", sa.Text(), nullable=True),
        sa.Column("tier", sa.Text(), nullable=False),
        sa.Column("via", sa.Text(), nullable=False),
        sa.Column("args_hash", sa.LargeBinary(), nullable=False),
        sa.Column("args_size", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("result_size", sa.Integer(), server_default="0", nullable=False),
        sa.Column("draft_id", sa.Text(), nullable=True),
        sa.Column("job_id", sa.Text(), nullable=True),
        sa.Column("note_commit", sa.Text(), nullable=True),
        sa.Column(
            "normalize_fixes", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column("eval_run_id", sa.Text(), nullable=True),
        sa.Column("principal_kind", sa.Text(), server_default="owner", nullable=False),
        sa.Column("device_id", sa.UUID(), nullable=True),
        sa.PrimaryKeyConstraint("id", "ts", name=op.f("pk_tool_call")),
        postgresql_partition_by="RANGE (ts)",
    )
    op.create_index(
        "ix_tool_call_client_connection_id_ts",
        "tool_call",
        ["client_connection_id", "ts"],
        unique=False,
    )
    op.create_index("ix_tool_call_tool_ts", "tool_call", ["tool", "ts"], unique=False)
    op.create_index("ix_tool_call_ts", "tool_call", ["ts"], unique=False)
    op.create_table(
        "upstream",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("ns", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("catalog_id", sa.Text(), nullable=True),
        sa.Column(
            "config_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column(
            "secret_slots",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("state", sa.Text(), server_default="active", nullable=False),
        sa.Column("last_error_scrubbed", sa.Text(), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_upstream")),
        sa.UniqueConstraint("ns", name=op.f("uq_upstream_ns")),
    )
    op.create_table(
        "auth_code",
        sa.Column("code_hash", sa.LargeBinary(), nullable=False),
        sa.Column("oauth_client_id", sa.UUID(), nullable=False),
        sa.Column("owner_id", sa.UUID(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("code_challenge", sa.Text(), nullable=False),
        sa.Column("code_challenge_method", sa.Text(), server_default="S256", nullable=False),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("client_label", sa.Text(), nullable=False),
        sa.Column("family", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["oauth_client_id"],
            ["oauth_client.id"],
            name=op.f("fk_auth_code_oauth_client_id_oauth_client"),
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["owner.id"], name=op.f("fk_auth_code_owner_id_owner")
        ),
        sa.PrimaryKeyConstraint("code_hash", name=op.f("pk_auth_code")),
    )
    op.create_index(
        op.f("ix_auth_code_oauth_client_id"), "auth_code", ["oauth_client_id"], unique=False
    )
    op.create_table(
        "client_connection",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("oauth_client_id", sa.UUID(), nullable=True),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("family", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("mode_override", sa.Text(), nullable=True),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("upstream_allow", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.Column("interactive", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("eval_run_id", sa.Text(), nullable=True),
        sa.Column("device_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_ip", sa.Text(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tainted_until", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["oauth_client_id"],
            ["oauth_client.id"],
            name=op.f("fk_client_connection_oauth_client_id_oauth_client"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_connection")),
    )
    op.create_index(
        op.f("ix_client_connection_oauth_client_id"),
        "client_connection",
        ["oauth_client_id"],
        unique=False,
    )
    op.create_table(
        "tool_catalog",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("upstream_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("exposed_name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("purpose_line", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "schema_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("annotations", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("effect", sa.Text(), server_default="send", nullable=False),
        sa.Column("effect_source", sa.Text(), server_default="default", nullable=False),
        sa.Column("tags_ru", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("tags_en", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("tsv", postgresql.TSVECTOR(), nullable=True),
        sa.Column("embedding", Vector(), nullable=True),
        sa.Column("def_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column("pinned_manual", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("pinned_auto", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("score", sa.Double(), server_default="0", nullable=False),
        sa.Column("long_running", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("secret_slots", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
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
            ["upstream_id"], ["upstream.id"], name=op.f("fk_tool_catalog_upstream_id_upstream")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tool_catalog")),
        sa.UniqueConstraint("exposed_name", name=op.f("uq_tool_catalog_exposed_name")),
        sa.UniqueConstraint("upstream_id", "name", name=op.f("uq_tool_catalog_upstream_id_name")),
    )
    op.create_index(
        "ix_tool_catalog_exposed_name_trgm",
        "tool_catalog",
        ["exposed_name"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"exposed_name": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_tool_catalog_name_trgm",
        "tool_catalog",
        ["name"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )
    op.create_index("ix_tool_catalog_status", "tool_catalog", ["status"], unique=False)
    op.create_index(
        "ix_tool_catalog_tsv", "tool_catalog", ["tsv"], unique=False, postgresql_using="gin"
    )
    op.create_table(
        "outbox",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("client_connection_id", sa.UUID(), nullable=True),
        sa.Column("catalog_id", sa.BigInteger(), nullable=False),
        sa.Column("args_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("preview_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("result_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["catalog_id"], ["tool_catalog.id"], name=op.f("fk_outbox_catalog_id_tool_catalog")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outbox")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_outbox_idempotency_key")),
    )
    op.create_index("ix_outbox_status_expires_at", "outbox", ["status", "expires_at"], unique=False)
    op.create_table(
        "token",
        sa.Column("hash", sa.LargeBinary(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("client_connection_id", sa.UUID(), nullable=False),
        sa.Column("family_id", sa.UUID(), nullable=True),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["client_connection_id"],
            ["client_connection.id"],
            name=op.f("fk_token_client_connection_id_client_connection"),
        ),
        sa.PrimaryKeyConstraint("hash", name=op.f("pk_token")),
    )
    op.create_index(
        op.f("ix_token_client_connection_id"), "token", ["client_connection_id"], unique=False
    )
    op.create_index("ix_token_family_id", "token", ["family_id"], unique=False)

    op.execute("INSERT INTO catalog_state (id, version) VALUES (1, 0)")
    exec_raw(TOOL_CALL_PARTITIONS_SQL)


# Monthly partitions of tool_call (UTC months). The call log module keeps creating
# partitions ahead of time; the DEFAULT partition is a safety net so no row is lost.
TOOL_CALL_PARTITIONS_SQL = """
CREATE OR REPLACE FUNCTION selfmcp_ensure_tool_call_partition(month_start date)
RETURNS text LANGUAGE plpgsql AS $$
DECLARE
    start_d date := date_trunc('month', month_start)::date;
    end_d   date := (date_trunc('month', month_start) + interval '1 month')::date;
    part    text := format('tool_call_y%sm%s', to_char(start_d, 'YYYY'), to_char(start_d, 'MM'));
BEGIN
    IF to_regclass(part) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %I PARTITION OF tool_call FOR VALUES FROM (%L) TO (%L)',
            part, start_d::text || ' 00:00:00+00', end_d::text || ' 00:00:00+00');
    END IF;
    RETURN part;
END
$$;

CREATE TABLE IF NOT EXISTS tool_call_default PARTITION OF tool_call DEFAULT;

SELECT selfmcp_ensure_tool_call_partition((now() AT TIME ZONE 'UTC')::date);
SELECT selfmcp_ensure_tool_call_partition(((now() AT TIME ZONE 'UTC') + interval '1 month')::date);
SELECT selfmcp_ensure_tool_call_partition(((now() AT TIME ZONE 'UTC') + interval '2 month')::date);
"""


def downgrade() -> None:
    raise NotImplementedError("expand-only migrations: restore from backup instead")

"""M4: registry snapshot, catalog annotations, tag/effect/embedding provenance, files store,
AI-scaffold projects, approved OCI registries (ADR 0050).

Revision ID: 0007_m4_catalog_content
Revises: 0006_m3_auth_code_upstream_allow
Create Date: 2026-12-03

New tables: ``registry_snapshot``, ``registry_entry`` (official MCP Registry import,
community/unreviewed), ``catalog_annotation`` (``catalog_annotate``, reversible), ``file``
(ARCH §4.12), ``scaffold_project``, ``scaffold_test_run``, ``oci_registry_allow``.
New columns: ``tool_catalog.{tags_source, tags_reviewed, effect_proposed,
effect_proposed_source, effect_reviewed_at, effect_reviewed_by, embedding_model,
embedded_at}``, ``upstream.{summary_words, summary_source}``.

Expand-only in alpha (ARCH §1.1, O25): existing rows get defaults (tags ``offline``,
unreviewed; nothing proposed); nothing is dropped or rewritten. No downgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_m4_catalog_content"
down_revision: str | None = "0006_m3_auth_code_upstream_allow"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOW = sa.text("now()")


def _ts(name: str, *, now: bool = False, nullable: bool = True) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(name, sa.DateTime(timezone=True), server_default=_NOW if now else None,
                     nullable=nullable)


def upgrade() -> None:
    # ---- tool_catalog / upstream columns
    op.add_column("tool_catalog", sa.Column("tags_source", sa.Text(),
                                            server_default="offline", nullable=False))
    op.add_column("tool_catalog", sa.Column("tags_reviewed", sa.Boolean(),
                                            server_default="false", nullable=False))
    op.add_column("tool_catalog", sa.Column("effect_proposed", sa.Text(), nullable=True))
    op.add_column("tool_catalog", sa.Column("effect_proposed_source", sa.Text(),
                                            nullable=True))
    op.add_column("tool_catalog", _ts("effect_reviewed_at"))
    op.add_column("tool_catalog", sa.Column("effect_reviewed_by", sa.Text(), nullable=True))
    op.add_column("tool_catalog", sa.Column("embedding_model", sa.Text(), nullable=True))
    op.add_column("tool_catalog", _ts("embedded_at"))
    op.add_column("upstream", sa.Column("summary_words", postgresql.ARRAY(sa.Text()),
                                        server_default="{}", nullable=False))
    op.add_column("upstream", sa.Column("summary_source", sa.Text(), nullable=True))

    # ---- registry snapshot
    op.create_table(
        "registry_snapshot",
        sa.Column("id", sa.Text(), nullable=False),
        _ts("started_at", now=True, nullable=False),
        _ts("finished_at"),
        sa.Column("state", sa.Text(), server_default="running", nullable=False),
        sa.Column("entry_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("skipped", sa.Integer(), server_default="0", nullable=False),
        sa.Column("sha256", sa.Text(), server_default="", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_registry_snapshot")),
    )
    op.create_index("ix_registry_snapshot_state_finished_at", "registry_snapshot",
                    ["state", "finished_at"], unique=False)
    op.create_table(
        "registry_entry",
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("registry_name", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column("is_latest", sa.Boolean(), server_default="true", nullable=False),
        _ts("published_at"),
        _ts("updated_at"),
        sa.Column("identifiers", postgresql.ARRAY(sa.Text()), server_default="{}",
                  nullable=False),
        sa.Column("doc_sha256", sa.Text(), nullable=False),
        sa.Column("server_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(["snapshot_id"], ["registry_snapshot.id"],
                                name=op.f("fk_registry_entry_snapshot_id_registry_snapshot"),
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("snapshot_id", "registry_name", "version",
                                name=op.f("pk_registry_entry")),
    )
    op.create_index("ix_registry_entry_registry_name", "registry_entry", ["registry_name"],
                    unique=False)
    op.create_index("ix_registry_entry_identifiers", "registry_entry", ["identifiers"],
                    unique=False, postgresql_using="gin")

    # ---- catalog_annotate
    op.create_table(
        "catalog_annotation",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("upstream_id", sa.Text(), nullable=False),
        sa.Column("summary_words", postgresql.ARRAY(sa.Text()), server_default="{}",
                  nullable=False),
        sa.Column("tags_en", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("tags_ru", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("previous_json", postgresql.JSONB(astext_type=sa.Text()),
                  server_default="{}", nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("call_id", sa.Text(), nullable=True),
        _ts("created_at", now=True, nullable=False),
        _ts("reverted_at"),
        sa.Column("reverted_by", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_catalog_annotation")),
    )
    op.create_index("ix_catalog_annotation_upstream_id", "catalog_annotation", ["upstream_id"],
                    unique=False)

    # ---- files store
    op.create_table(
        "file",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("mime", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), server_default="", nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("saved", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("principal_id", sa.Text(), server_default="owner", nullable=False),
        sa.Column("upstream_id", sa.Text(), nullable=True),
        sa.Column("call_id", sa.Text(), nullable=True),
        _ts("created_at", now=True, nullable=False),
        _ts("expires_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_file")),
    )
    op.create_index("ix_file_expires_at", "file", ["expires_at"], unique=False)

    # ---- AI scaffold
    op.create_table(
        "scaffold_project",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), server_default="", nullable=False),
        sa.Column("principal_id", sa.Text(), server_default="owner", nullable=False),
        sa.Column("connection_id", sa.UUID(), nullable=True),
        sa.Column("head_sha", sa.Text(), nullable=True),
        sa.Column("approved_sha", sa.Text(), nullable=True),
        sa.Column("connector_id", sa.Text(), nullable=True),
        _ts("created_at", now=True, nullable=False),
        _ts("updated_at", now=True, nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_scaffold_project")),
    )
    op.create_table(
        "scaffold_test_run",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("connection_id", sa.UUID(), nullable=True),
        _ts("started_at", now=True, nullable=False),
        sa.Column("status", sa.Text(), server_default="running", nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["name"], ["scaffold_project.name"],
                                name=op.f("fk_scaffold_test_run_name_scaffold_project")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scaffold_test_run")),
    )
    op.create_index("ix_scaffold_test_run_connection_id_started_at", "scaffold_test_run",
                    ["connection_id", "started_at"], unique=False)

    # ---- third-party OCI registries
    op.create_table(
        "oci_registry_allow",
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("approval_id", sa.Text(), nullable=True),
        sa.Column("actor", sa.Text(), server_default="owner", nullable=False),
        _ts("approved_at", now=True, nullable=False),
        sa.PrimaryKeyConstraint("host", name=op.f("pk_oci_registry_allow")),
    )


def downgrade() -> None:
    raise NotImplementedError("expand-only in alpha: downgrade is not supported")

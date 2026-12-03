"""Catalog tables (ARCH §3, §4, §16): upstream, tool_catalog, catalog_state."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base
from selfmcp_core.db.types import Vector


class Upstream(Base):
    """One row per connector **instance** (ARCH §4.2a); "upstream" stays the internal word."""

    __tablename__ = "upstream"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    ns: Mapped[str] = mapped_column(Text, unique=True)  # <= 12 chars, owner-editable
    kind: Mapped[str] = mapped_column(Text)  # builtin|connector (M1 rows: remote|runner)
    # v3 (ADR 0020 #5). NULL for builtins and M1 rows not yet re-installed via a manifest.
    connector_id: Mapped[str | None] = mapped_column(Text, ForeignKey("connector.id"),
                                                     index=True)
    title: Mapped[str | None] = mapped_column(Text)  # instance title on hits and drafts
    run_mode: Mapped[str | None] = mapped_column(Text)  # on_demand|service
    notify_enabled: Mapped[bool] = mapped_column(Boolean, server_default="false")
    notify_previews: Mapped[bool] = mapped_column(Boolean, server_default="false")
    account_label: Mapped[str | None] = mapped_column(Text)  # "connected as", from setup
    # M4 (ADR 0050): capability-map words for this service and where they came from
    # (contracts.curated.TagSource); set by curated data, the tagger or catalog_annotate.
    summary_words: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    summary_source: Mapped[str | None] = mapped_column(Text)
    catalog_id: Mapped[str | None] = mapped_column(Text)  # curated catalog entry (M3)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    secret_slots: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    state: Mapped[str] = mapped_column(Text, server_default="active")
    last_error_scrubbed: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class ToolCatalog(Base):
    __tablename__ = "tool_catalog"
    __table_args__ = (
        UniqueConstraint("upstream_id", "name"),
        Index("ix_tool_catalog_status", "status"),
        Index("ix_tool_catalog_tsv", "tsv", postgresql_using="gin"),
        Index("ix_tool_catalog_exposed_name_trgm", "exposed_name", postgresql_using="gin",
              postgresql_ops={"exposed_name": "gin_trgm_ops"}),
        Index("ix_tool_catalog_name_trgm", "name", postgresql_using="gin",
              postgresql_ops={"name": "gin_trgm_ops"}),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    upstream_id: Mapped[str] = mapped_column(Text, ForeignKey("upstream.id"))
    name: Mapped[str] = mapped_column(Text)  # upstream-native
    exposed_name: Mapped[str] = mapped_column(Text, unique=True)
    description: Mapped[str] = mapped_column(Text, server_default="")
    purpose_line: Mapped[str] = mapped_column(Text, server_default="")
    schema_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    annotations: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    effect: Mapped[str] = mapped_column(Text, server_default="send")  # unclassified = send
    effect_source: Mapped[str] = mapped_column(Text, server_default="default")
    tags_ru: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    tags_en: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    tsv: Mapped[Any | None] = mapped_column(TSVECTOR)  # maintained by catalog/search
    embedding: Mapped[Any | None] = mapped_column(Vector())
    def_hash: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="active")
    pinned_manual: Mapped[bool] = mapped_column(Boolean, server_default="false")
    pinned_auto: Mapped[bool] = mapped_column(Boolean, server_default="false")
    score: Mapped[float] = mapped_column(Double, server_default="0")
    long_running: Mapped[bool] = mapped_column(Boolean, server_default="false")
    secret_slots: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    # M3: needs ``msg:read`` and taints the session (manifest hint, raise-only).
    sensitive_output: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # M4 (ADR 0050). Tag provenance: unreviewed sources count half (ADR 0020 #3).
    tags_source: Mapped[str] = mapped_column(Text, server_default="offline")
    tags_reviewed: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # Effect proposal waiting for the (bulk) effects review; NULL = nothing pending.
    effect_proposed: Mapped[str | None] = mapped_column(Text)
    effect_proposed_source: Mapped[str | None] = mapped_column(Text)
    effect_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    effect_reviewed_by: Mapped[str | None] = mapped_column(Text)
    # Which model wrote ``embedding`` (re-embed on model change), and when.
    embedding_model: Mapped[str | None] = mapped_column(Text)
    embedded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Catalog hold (quarantined / changed): core-written reason, and the accepted
    # {description, def_hash} before a ``changed`` hold (ADR 0052 #5).
    hold_reason: Mapped[str | None] = mapped_column(Text)
    held_previous: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class CatalogState(Base):
    """Single row (id = 1): catalog version, capability map, pin publish throttle."""

    __tablename__ = "catalog_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, server_default="0")
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    capability_map: Mapped[str] = mapped_column(Text, server_default="")
    pins_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------- M4 (ADR 0050)

class RegistrySnapshotRow(Base):
    """One import run of the official MCP Registry (contracts.curated.RegistrySnapshot)."""

    __tablename__ = "registry_snapshot"
    __table_args__ = (Index("ix_registry_snapshot_state_finished_at", "state", "finished_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "rs_..."
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(Text, server_default="running")
    entry_count: Mapped[int] = mapped_column(Integer, server_default="0")
    skipped: Mapped[int] = mapped_column(Integer, server_default="0")
    sha256: Mapped[str] = mapped_column(Text, server_default="")
    error: Mapped[str | None] = mapped_column(Text)  # code-like, scrubbed


class RegistryEntryRow(Base):
    """One ``server.json`` of a snapshot, stored as data (community, unreviewed)."""

    __tablename__ = "registry_entry"
    __table_args__ = (
        Index("ix_registry_entry_registry_name", "registry_name"),
        Index("ix_registry_entry_identifiers", "identifiers", postgresql_using="gin"),
    )

    snapshot_id: Mapped[str] = mapped_column(
        Text, ForeignKey("registry_snapshot.id", ondelete="CASCADE"), primary_key=True)
    registry_name: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text, server_default="active")
    is_latest: Mapped[bool] = mapped_column(Boolean, server_default="true")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # "npm:<pkg>", "pypi:<pkg>", "oci:<image>", "remote:<url>" for offline lookups
    identifiers: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    doc_sha256: Mapped[str] = mapped_column(Text)
    server_json: Mapped[dict[str, Any]] = mapped_column(JSONB)


class CatalogAnnotationRow(Base):
    """``catalog_annotate`` writes, reversible in the panel (contracts.curated.Annotation)."""

    __tablename__ = "catalog_annotation"
    __table_args__ = (Index("ix_catalog_annotation_upstream_id", "upstream_id"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "an_..."
    upstream_id: Mapped[str] = mapped_column(Text)  # no FK: history outlives the instance
    summary_words: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    tags_en: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    tags_ru: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    previous_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    principal_id: Mapped[str] = mapped_column(Text)
    call_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reverted_by: Mapped[str | None] = mapped_column(Text)

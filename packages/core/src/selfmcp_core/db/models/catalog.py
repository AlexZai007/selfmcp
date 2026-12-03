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

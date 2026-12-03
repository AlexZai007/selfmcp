"""Connector tables (ARCH §4, §16; ADR 0017, ADR 0020). ``connector`` = approved manifest +
pinned artifact + derived trust; instances are ``upstream`` rows (models/catalog.py)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base

_UUID_DEFAULT = text("gen_random_uuid()")


class Connector(Base):
    __tablename__ = "connector"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # manifest id (slug)
    trust: Mapped[str] = mapped_column(Text)  # derived from the source, never the manifest
    source_kind: Mapped[str] = mapped_column(Text)  # remote|npm|pypi|oci|git|local
    catalog_id: Mapped[str | None] = mapped_column(Text)
    manifest_json: Mapped[dict[str, Any]] = mapped_column(JSONB)  # owner-approved copy
    manifest_hash: Mapped[str] = mapped_column(Text)
    artifact_digest: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class ConnectorSource(Base):
    """Uploaded/first-party tarballs (``/data/connectors/src/<id>/<sha256>/``)."""

    __tablename__ = "connector_source"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=_UUID_DEFAULT)
    connector_id: Mapped[str] = mapped_column(Text, ForeignKey("connector.id"), index=True)
    sha256: Mapped[str] = mapped_column(Text)
    path: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class ConnectorUpdate(Base):
    """Update proposal: artifact/manifest/tool-definition diff awaiting the owner."""

    __tablename__ = "connector_update"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=_UUID_DEFAULT)
    connector_id: Mapped[str] = mapped_column(Text, ForeignKey("connector.id"), index=True)
    from_digest: Mapped[str | None] = mapped_column(Text)
    to_digest: Mapped[str] = mapped_column(Text)
    diff_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(Text)


class ConnectorEventRow(Base):
    """Events from service instances; never carry a principal (IMP-8). Retention 7 d,
    per-instance caps in ``contracts.connectors.EventCaps``."""

    __tablename__ = "connector_event"
    __table_args__ = (
        Index("ix_connector_event_upstream_id_ts", "upstream_id", "ts"),
        Index("ix_connector_event_type_ts", "type", "ts"),
        Index("ix_connector_event_expires_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # server ULID
    upstream_id: Mapped[str] = mapped_column(Text, ForeignKey("upstream.id"))
    type: Mapped[str] = mapped_column(Text)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    data_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # non-sensitive only
    data_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)  # sensitive: server key
    size_bytes: Mapped[int] = mapped_column(Integer, server_default="0")
    sensitive: Mapped[bool] = mapped_column(Boolean, server_default="false")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationRuleRow(Base):
    """Owner rule bound to one instance + one event type (ADR 0020 #22)."""

    __tablename__ = "notification_rule"
    __table_args__ = (Index("ix_notification_rule_upstream_id_event_type",
                            "upstream_id", "event_type"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=_UUID_DEFAULT)
    upstream_id: Mapped[str] = mapped_column(Text, ForeignKey("upstream.id"))
    event_type: Mapped[str] = mapped_column(Text)
    filter_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    sinks: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{log}")
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class ConnectorAudit(Base):
    """Every lifecycle transition, review decision and setup outcome (no secrets)."""

    __tablename__ = "connector_audit"
    __table_args__ = (Index("ix_connector_audit_ts", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    connector_id: Mapped[str | None] = mapped_column(Text)
    upstream_id: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text)  # owner | system | connector:<instance>
    action: Mapped[str] = mapped_column(Text)
    detail_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")  # scrubbed

"""M4 content tables (ADR 0050): files store, AI-scaffold projects and test runs, approved
third-party OCI registries. Skills and profile live on disk (``/data/skills``,
``/data/profile``) and have no tables."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base


class FileRow(Base):
    """``/data/files/<yyyy>/<id>`` (ARCH §4.12, §16; contracts.files.FileRecord)."""

    __tablename__ = "file"
    __table_args__ = (Index("ix_file_expires_at", "expires_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "f_..."
    mime: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text, server_default="")
    path: Mapped[str] = mapped_column(Text)  # relative to the data dir
    saved: Mapped[bool] = mapped_column(Boolean, server_default="false")
    principal_id: Mapped[str] = mapped_column(Text, server_default="owner")
    space_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # M7, 0011
    upstream_id: Mapped[str | None] = mapped_column(Text)
    call_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ScaffoldProjectRow(Base):
    """An AI-scaffolded connector project (``/data/connectors/user/<name>``, own git repo)."""

    __tablename__ = "scaffold_project"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    language: Mapped[str] = mapped_column(Text)  # python|node
    purpose: Mapped[str] = mapped_column(Text, server_default="")
    principal_id: Mapped[str] = mapped_column(Text, server_default="owner")
    connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    head_sha: Mapped[str | None] = mapped_column(Text)
    approved_sha: Mapped[str | None] = mapped_column(Text)  # last installed version
    connector_id: Mapped[str | None] = mapped_column(Text)  # set once installed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class ScaffoldTestRunRow(Base):
    """``connectors_test`` runs: the 10/h per connection quota survives restarts."""

    __tablename__ = "scaffold_test_run"
    __table_args__ = (Index("ix_scaffold_test_run_connection_id_started_at",
                            "connection_id", "started_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, ForeignKey("scaffold_project.name"))
    connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    status: Mapped[str] = mapped_column(Text, server_default="running")
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class OciRegistryAllow(Base):
    """Third-party OCI registries the owner approved (``registry.allow``)."""

    __tablename__ = "oci_registry_allow"

    host: Mapped[str] = mapped_column(Text, primary_key=True)
    approval_id: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text, server_default="owner")
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                  server_default=func.now())

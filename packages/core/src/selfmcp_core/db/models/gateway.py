"""Gateway tables (ARCH §4.6, §7.2): job (async calls), outbox (send drafts)."""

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
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base


class Job(Base):
    __tablename__ = "job"
    __table_args__ = (Index("ix_job_expires_at", "expires_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "j_..."
    call_id: Mapped[str] = mapped_column(Text)
    exposed_name: Mapped[str] = mapped_column(Text)
    client_connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    status: Mapped[str] = mapped_column(Text, server_default="running")
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # scrubbed
    result_ref: Mapped[str | None] = mapped_column(Text)  # files store id (M4)
    error_scrubbed: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # M7 (0011): whose job it is; guests read only their own (G14). NULL = before M7.
    principal_id: Mapped[str | None] = mapped_column(Text)


class OutboxDraft(Base):
    __tablename__ = "outbox"
    __table_args__ = (Index("ix_outbox_status_expires_at", "status", "expires_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "d_..."
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    client_connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    catalog_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("tool_catalog.id"))
    args_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    preview_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # M3 real outbox (migration 0005, ADR 0040). All nullable / defaulted: M1 drafts stay.
    upstream_id: Mapped[str | None] = mapped_column(Text)  # instance (no FK: history)
    principal_id: Mapped[str] = mapped_column(Text, server_default="owner")
    # M7 (0011): the share link a guest draft came from; revoke rejects them (G16, G22)
    link_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    exposed_name: Mapped[str | None] = mapped_column(Text)  # as approved; guards renames
    def_hash: Mapped[str | None] = mapped_column(Text)  # tool definition at draft time
    title: Mapped[str | None] = mapped_column(Text)  # core-written, safe for notify sinks
    key_id: Mapped[str] = mapped_column(Text, server_default="outbox.key")  # or "vaultd"
    tainted: Mapped[bool] = mapped_column(Boolean, server_default="false")
    approval_id: Mapped[str | None] = mapped_column(Text)  # approval.id that decided it
    approval_method: Mapped[str | None] = mapped_column(Text)  # passkey|totp|cli
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    sending_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expiring_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expired_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

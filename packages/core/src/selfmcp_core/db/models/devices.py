"""Device tables (ARCH §5.5, §16; ADR 0018, ADR 0020 #28-#31). Devices are labels the owner
picks at consent, never permission subjects; facts are untrusted hints."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base


class Device(Base):
    __tablename__ = "device"
    __table_args__ = (
        Index("ix_device_principal_id", "principal_id"),
        # One live device per name per principal, case-insensitive (migration 0004).
        Index("ux_device_principal_name", "principal_id", text("lower(name)"), unique=True,
              postgresql_where=text("revoked_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    principal_id: Mapped[str] = mapped_column(Text)  # owner | guest:<uuid> (never in alpha)
    name: Mapped[str] = mapped_column(Text)  # display only; matching is by id
    kind: Mapped[str] = mapped_column(Text)  # computer|account_surface|cloud_session
    os: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    approved_by: Mapped[str] = mapped_column(Text)  # owner auth event: passkey|totp|cli|wizard
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeviceFactRow(Base):
    __tablename__ = "device_fact"

    device_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("device.id"), primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)  # vocabulary (contracts.devices)
    value: Mapped[str] = mapped_column(Text, primary_key=True)
    source: Mapped[str] = mapped_column(Text)  # installer|helper|owner
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                  server_default=func.now())

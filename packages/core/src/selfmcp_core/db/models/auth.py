"""Auth tables (ARCH §5, §16): owner, oauth_client, client_connection, token, auth_code,
auth_event."""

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
    LargeBinary,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base

_UUID_DEFAULT = text("gen_random_uuid()")


class Owner(Base):
    __tablename__ = "owner"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=_UUID_DEFAULT)
    login: Mapped[str] = mapped_column(Text, unique=True)
    pw_hash: Mapped[str] = mapped_column(Text)
    pw_mode: Mapped[str] = mapped_column(Text, server_default="simple")  # simple|advanced
    totp_secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary)  # server-key encrypted
    recovery_codes: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")  # hashes
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class OAuthClient(Base):
    __tablename__ = "oauth_client"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=_UUID_DEFAULT)
    client_id: Mapped[str] = mapped_column(Text, unique=True)  # CIMD URL or generated id
    kind: Mapped[str] = mapped_column(Text)  # cimd|dcr|static
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    verified: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ClientConnection(Base):
    __tablename__ = "client_connection"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=_UUID_DEFAULT)
    oauth_client_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oauth_client.id"), index=True)
    label: Mapped[str] = mapped_column(Text)
    family: Mapped[str] = mapped_column(Text)  # claude-code|claude-web|codex|other
    mode: Mapped[str] = mapped_column(Text)  # full|compact
    mode_override: Mapped[str | None] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    upstream_allow: Mapped[list[str] | None] = mapped_column(ARRAY(Text))  # NULL = all
    interactive: Mapped[bool] = mapped_column(Boolean, server_default="true")
    eval_run_id: Mapped[str | None] = mapped_column(Text)
    device_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # ADR 0004
    # v3 (fix F8). No FK on device_id: M1 rows predate the device table (expand-only).
    principal_id: Mapped[str] = mapped_column(Text, server_default="owner")
    client_verified: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ip: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tainted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # M3 (migration 0005): why it is tainted, and the consent preset the owner picked.
    taint_reason: Mapped[str | None] = mapped_column(Text)
    preset: Mapped[str | None] = mapped_column(Text)  # full|read-only|custom


class Token(Base):
    """Opaque tokens; only SHA-256 of the token is stored."""

    __tablename__ = "token"
    __table_args__ = (Index("ix_token_family_id", "family_id"),)

    hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)  # static|access|refresh
    client_connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("client_connection.id"), index=True)
    family_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    resource: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthCode(Base):
    __tablename__ = "auth_code"

    code_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    oauth_client_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oauth_client.id"), index=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("owner.id"))
    redirect_uri: Mapped[str] = mapped_column(Text)
    code_challenge: Mapped[str] = mapped_column(Text)
    code_challenge_method: Mapped[str] = mapped_column(Text, server_default="S256")
    resource: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    client_label: Mapped[str] = mapped_column(Text)
    family: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    # M3 (migration 0006): the upstream allow-list picked on the consent page; copied to
    # ``client_connection.upstream_allow`` when the code is exchanged. NULL = all.
    upstream_allow: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthEvent(Base):
    __tablename__ = "auth_event"
    __table_args__ = (Index("ix_auth_event_ts", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    kind: Mapped[str] = mapped_column(Text)
    ip: Mapped[str | None] = mapped_column(Text)
    client_id: Mapped[str | None] = mapped_column(Text)
    ok: Mapped[bool] = mapped_column(Boolean)
    detail_scrubbed: Mapped[str | None] = mapped_column(Text)

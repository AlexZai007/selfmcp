"""Approvals, panel sessions, Inbox, Web Push, upstream OAuth state, network sightings
(ARCH §5.4, §5.6 IMP-9, §7, §16; ADR 0040)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, LargeBinary, Text, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base


class ApprovalRow(Base):
    """One challenge and what became of it. ``verified_at`` and ``used_at`` are set by
    compare-and-set, which is what makes an approval single use across processes."""

    __tablename__ = "approval"
    __table_args__ = (
        Index("ix_approval_expires_at", "expires_at"),
        Index("ix_approval_action_target", "action", "target"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "ch_..."
    action: Mapped[str] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text)
    field: Mapped[str | None] = mapped_column(Text)
    draft_id: Mapped[str | None] = mapped_column(Text)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    challenge: Mapped[bytes] = mapped_column(LargeBinary)  # contracts.challenge_digest
    methods: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(server_default="0")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    method: Mapped[str | None] = mapped_column(Text)  # passkey|totp
    credential_id: Mapped[bytes | None] = mapped_column(LargeBinary)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(Text)


class PanelSessionRow(Base):
    __tablename__ = "panel_session"
    __table_args__ = (Index("ix_panel_session_expires_at", "expires_at"),)

    id_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)  # SHA-256(cookie)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("owner.id"),
                                                index=True)
    method: Mapped[str] = mapped_column(Text)  # passkey|password+totp|password|recovery
    csrf_secret: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fresh_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InboxItemRow(Base):
    """Upstream questions and notices (contracts.inbox). Drafts and update proposals keep
    their own tables; the panel Inbox reads all three."""

    __tablename__ = "inbox_item"
    __table_args__ = (
        Index("ix_inbox_item_status_created_at", "status", "created_at"),
        Index("ix_inbox_item_upstream_id", "upstream_id"),
        # Same key while pending = same item (two processes cannot file a question twice).
        Index("ux_inbox_item_dedupe_pending", "dedupe_key", unique=True,
              postgresql_where=text("status = 'pending' AND dedupe_key IS NOT NULL")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "q_..." | "n_..."
    kind: Mapped[str] = mapped_column(Text)  # question|notice
    topic: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    upstream_id: Mapped[str | None] = mapped_column(Text, ForeignKey("upstream.id"))
    principal_id: Mapped[str] = mapped_column(Text, server_default="owner")
    connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    body_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")  # scrubbed
    answer_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)  # until handed over
    dedupe_key: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_via: Mapped[str | None] = mapped_column(Text)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushSubscription(Base):
    """Web Push subscription of the installed panel PWA (ARCH §7.3)."""

    __tablename__ = "push_subscription"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("owner.id"),
                                                index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    keys_sealed: Mapped[bytes] = mapped_column(LargeBinary)  # p256dh + auth, server-key sealed
    label: Mapped[str | None] = mapped_column(Text)
    previews: Mapped[bool] = mapped_column(server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(server_default="0")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UpstreamOAuthState(Base):
    """Pending upstream OAuth logins: ``state`` bound to principal + instance, PKCE verifier
    sealed, expected issuer (ARCH §4.6). Tokens themselves are secret outputs in the vault."""

    __tablename__ = "upstream_oauth_state"
    __table_args__ = (Index("ix_upstream_oauth_state_expires_at", "expires_at"),)

    state_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    upstream_id: Mapped[str] = mapped_column(Text, ForeignKey("upstream.id"), index=True)
    principal_id: Mapped[str] = mapped_column(Text)
    panel_session_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    verifier_sealed: Mapped[bytes] = mapped_column(LargeBinary)
    issuer: Mapped[str] = mapped_column(Text)
    redirect_uri: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConnectionNetwork(Base):
    """Networks a connection's tokens were used from (IMP-9): a first sighting of a new
    network raises an owner alert. ``network`` is a /24 or /48 prefix, never a full address."""

    __tablename__ = "connection_network"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("client_connection.id"), primary_key=True)
    network: Mapped[str] = mapped_column(Text, primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                    server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                   server_default=func.now())
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

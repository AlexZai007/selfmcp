"""Spaces and guest share links (ARCH §15A, §16; ADR 0088, migration 0011).

Link tokens, login codes and guest tokens are stored as hashes only; guest e-mail
addresses are visible to the owner and matched by a keyed hash (``email_hash``).
Guest tokens live in ``guest_token``, never in ``token`` (owner credentials, G7).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, LargeBinary, Text, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base


def _id() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True,
                         server_default=text("gen_random_uuid()"))


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class SpaceRow(Base):
    __tablename__ = "space"

    id: Mapped[uuid.UUID] = _id()
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, server_default="")
    conventions: Mapped[str] = mapped_column(Text, server_default="")
    who_is_who: Mapped[str] = mapped_column(Text, server_default="")
    fed_group_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # beta
    created_at: Mapped[datetime] = _created()
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SpaceItemRow(Base):
    __tablename__ = "space_item"
    __table_args__ = (
        Index("ux_space_item_space_kind_ref", "space_id", "kind", "ref", unique=True),
    )

    id: Mapped[uuid.UUID] = _id()
    space_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("space.id"))
    kind: Mapped[str] = mapped_column(Text)  # notes|file|secret|tool
    ref: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class ShareLinkRow(Base):
    __tablename__ = "share_link"
    __table_args__ = (
        Index("ux_share_link_token_hash", "token_hash", unique=True),
        Index("ix_share_link_space_id", "space_id"),
    )

    id: Mapped[uuid.UUID] = _id()
    space_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("space.id"))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary)  # SHA-256 of the token
    label: Mapped[str] = mapped_column(Text)
    perms_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    require_login: Mapped[bool] = mapped_column(Boolean, server_default="true")
    allowed_emails: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    created_by: Mapped[str] = mapped_column(Text, server_default="owner")
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[str | None] = mapped_column(Text)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_network: Mapped[str | None] = mapped_column(Text)  # country / network label only


class GuestRow(Base):
    __tablename__ = "guest"
    __table_args__ = (
        Index("ux_guest_link_email_hash", "link_id", "email_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = _id()
    link_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("share_link.id"))
    email_hash: Mapped[str | None] = mapped_column(Text)  # NULL = the link's anonymous guest
    email: Mapped[str | None] = mapped_column(Text)  # owner-visible only
    display_name: Mapped[str | None] = mapped_column(Text)  # safe_display_name or NULL
    verified: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = _created()
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SpaceMessageRow(Base):
    __tablename__ = "space_message"
    __table_args__ = (Index("ix_space_message_space_created", "space_id", "created_at"),)

    id: Mapped[uuid.UUID] = _id()
    space_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("space.id"))
    author_kind: Mapped[str] = mapped_column(Text)  # owner|owner-agent|guest
    author_id: Mapped[str] = mapped_column(Text)  # from the credential only
    author_label: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    mentions: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    task_state: Mapped[str | None] = mapped_column(Text)  # open|done
    link_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    call_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class NoteProvenanceRow(Base):
    __tablename__ = "note_provenance"

    path: Mapped[str] = mapped_column(Text, primary_key=True)
    space_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    principal_id: Mapped[str] = mapped_column(Text)  # guest:<uuid> (last guest writer)
    first_commit: Mapped[str] = mapped_column(Text)
    last_commit: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleared_by: Mapped[str | None] = mapped_column(Text)


class GuestLoginRow(Base):
    __tablename__ = "guest_login"
    __table_args__ = (Index("ix_guest_login_link_created", "link_id", "created_at"),)

    id: Mapped[uuid.UUID] = _id()
    link_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("share_link.id"))
    email_hash: Mapped[str] = mapped_column(Text)
    code_hash: Mapped[bytes] = mapped_column(LargeBinary)  # contracts.spaces.code_hash
    browser_hash: Mapped[bytes] = mapped_column(LargeBinary)  # the starting browser's cookie
    state_hash: Mapped[bytes] = mapped_column(LargeBinary)  # OAuth state of the flow
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    ip: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GuestToken(Base):
    __tablename__ = "guest_token"
    __table_args__ = (Index("ix_guest_token_link_id", "link_id"),)

    hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)  # access|refresh
    link_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("share_link.id"))
    guest_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("guest.id"))
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

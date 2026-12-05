"""Vault tables (ARCH §6, §16; ADR 0040). Written and read by vaultd only (its own
psycopg connection); the app sees metadata through the ``list_meta`` RPC. Everything
secret is ciphertext: ``wrapped_key`` is the item key under VK (personal) or SK_class
(service), ``ciphertext`` is AES-256-GCM with aad = item id ‖ version.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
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


class VaultMeta(Base):
    """Single row (id = 1): KDF parameters, wrapped keys, relock policy and clock."""

    __tablename__ = "vault_meta"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    kdf_params: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    wrapped_vk: Mapped[bytes | None] = mapped_column(LargeBinary)  # under the password KEK
    wrapped_vk_recovery: Mapped[bytes | None] = mapped_column(LargeBinary)  # under RK
    wrapped_sk: Mapped[bytes | None] = mapped_column(LargeBinary)  # SK_class under server.key
    # Owner factors pinned by vaultd: sealed list of passkey ids + public keys, and the
    # approval TOTP secret. Opaque to the app; a changed ``passkey`` row cannot add a key.
    passkey_pin: Mapped[bytes | None] = mapped_column(LargeBinary)
    totp_sealed: Mapped[bytes | None] = mapped_column(LargeBinary)
    relock_after_s: Mapped[int] = mapped_column(Integer, server_default="604800")  # 7 d
    max_unlock_s: Mapped[int] = mapped_column(Integer, server_default="2592000")  # 30 d
    unlocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_activity: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_reason: Mapped[str | None] = mapped_column(Text)
    # ADR 0096: reveals need no per-value approval while unlocked (owner-configurable)
    reveal_open: Mapped[bool] = mapped_column(Boolean, server_default="true")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class VaultItem(Base):
    __tablename__ = "vault_item"
    __table_args__ = (
        Index("ix_vault_item_class_type", "class", "type"),
        Index("ix_vault_item_bound_upstreams", "bound_upstreams", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "v_..."
    type: Mapped[str] = mapped_column(Text)  # login|token|api_key|card|note|document|ssh_key|totp
    cls: Mapped[str] = mapped_column("class", Text)  # personal|service
    title: Mapped[str] = mapped_column(Text)  # plaintext metadata (ARCH §6.5)
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    field_names: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    bound_upstreams: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    # manual | migration | federation:<group> | setup:<upstream>/<slot> | output:<upstream>/<slot>
    origin: Mapped[str] = mapped_column(Text, server_default="manual")
    # True for items core made for a slot: the only items an output is ever written into
    # (ADR 0020 #19). Never true for an item the owner created.
    core_created: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    trashed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VaultBlob(Base):
    """Document photos: AES-GCM in 1 MiB chunks (ARCH §6.6)."""

    __tablename__ = "vault_blob"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[str] = mapped_column(Text, ForeignKey("vault_item.id"), index=True)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    size: Mapped[int] = mapped_column(Integer)  # plaintext bytes of this chunk
    last: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class VaultSlot(Base):
    """Declared connector slots and what they are bound to (ARCH §4.5, §4.11)."""

    __tablename__ = "vault_slot"
    __table_args__ = (Index("ix_vault_slot_item_id", "item_id"),)

    # No FK: vaultd must not depend on the order the app writes its instance rows in.
    upstream_id: Mapped[str] = mapped_column(Text, primary_key=True)
    slot: Mapped[str] = mapped_column(Text, primary_key=True)
    direction: Mapped[str] = mapped_column(Text)  # input|output
    item_id: Mapped[str | None] = mapped_column(Text, ForeignKey("vault_item.id"))
    field: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())


class Passkey(Base):
    """Owner passkeys as the app sees them (login, labels). The keys approvals are
    verified against are the ones vaultd pinned (``vault_meta.passkey_pin``)."""

    __tablename__ = "passkey"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("owner.id"),
                                                index=True)
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary)  # COSE
    sign_count: Mapped[int] = mapped_column(BigInteger, server_default="0")
    label: Mapped[str] = mapped_column(Text)
    transports: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    aaguid: Mapped[str | None] = mapped_column(Text)
    backup_eligible: Mapped[bool] = mapped_column(Boolean, server_default="false")
    backup_state: Mapped[bool] = mapped_column(Boolean, server_default="false")
    prf_salt: Mapped[bytes | None] = mapped_column(LargeBinary)
    prf_wrapped_vk: Mapped[bytes | None] = mapped_column(LargeBinary)  # VK under KEK_pk
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

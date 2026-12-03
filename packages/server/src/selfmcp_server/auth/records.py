"""Plain records the auth store returns (decoupled from the ORM)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class OwnerRec:
    id: uuid.UUID
    login: str
    pw_hash: str
    totp_secret_enc: bytes | None


@dataclass
class ClientRec:
    id: uuid.UUID
    client_id: str
    kind: str                      # cimd | dcr | static
    metadata: dict[str, Any]
    verified: bool
    created_at: datetime
    last_used_at: datetime | None = None


@dataclass
class ConnectionRec:
    id: uuid.UUID
    label: str
    family: str
    mode: str
    scopes: list[str]
    created_at: datetime
    oauth_client_id: uuid.UUID | None = None
    mode_override: str | None = None
    eval_run_id: str | None = None
    device_id: uuid.UUID | None = None
    upstream_allow: list[str] | None = None  # None = every upstream (F1)
    preset: str | None = None  # full | read-only | custom (M3, shown in the panel)
    last_used_at: datetime | None = None
    last_ip: str | None = None
    revoked_at: datetime | None = None


@dataclass
class TokenRec:
    hash: bytes
    kind: str                      # static | access | refresh
    connection_id: uuid.UUID
    resource: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime
    family_id: uuid.UUID | None = None
    used_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass
class CodeRec:
    code_hash: bytes
    oauth_client_id: uuid.UUID
    owner_id: uuid.UUID
    redirect_uri: str
    code_challenge: str
    resource: str
    scopes: list[str]
    client_label: str
    family: str
    mode: str
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None = None
    upstream_allow: list[str] | None = None  # consent choice; None = every upstream


@dataclass
class BearerRow:
    """One bearer lookup: token + its connection + the OAuth client id string."""

    token: TokenRec
    connection: ConnectionRec
    client_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

"""Who is calling (PLAN M1 Interfaces; v3: ARCH §5.5, ADR 0018, ADR 0020 #28).

Every field is fixed server-side from the credential record. Nothing a client sends
(headers, ``_meta``, ``clientInfo``, arguments, message text) is ever read into it (IMP-1).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from selfmcp_core.contracts.types import ClientFamily, Mode, PrincipalKind

OWNER_PRINCIPAL_ID = "owner"
GUEST_PREFIX = "guest:"


def guest_principal_id(guest_id: UUID) -> str:
    return f"{GUEST_PREFIX}{guest_id}"


@dataclass(frozen=True)
class Principal:
    connection_id: UUID
    client_family: ClientFamily  # from the verified OAuth client or owner-chosen (static)
    client_label: str  # display only; NEVER a permission subject (IMP-2)
    mode: Mode
    scopes: frozenset[str]  # M1: {"mcp"} = all; M2 splits (ARCH §5.3)
    token_kind: Literal["static", "oauth"]
    eval_run_id: str | None = None
    kind: PrincipalKind = "owner"
    space_id: UUID | None = None
    link_id: UUID | None = None
    # Device the credential is bound to (set at token issue, never from client input).
    # None only for legacy M1 static tokens ("device unknown").
    device_id: UUID | None = None
    # v3 (ADR 0018 #1). "" = derive: "owner" for owners; guests must pass "guest:<uuid>".
    principal_id: str = ""
    # True only for CIMD-verified clients, the claude.ai redirect, owner-issued static
    # tokens, or a connection the owner explicitly trusted as a family (ADR 0020 #32).
    client_verified: bool = False
    # Upstream allow-list of the connection (ids or namespaces) from
    # ``client_connection.upstream_allow``; None = every upstream (fix F1).
    upstream_allow: frozenset[str] | None = None
    # Owner's per-device / per-client MCP access (ADR 0099): (upstream id or namespace,
    # mode) with mode "off" (hidden and uncallable), "read" (read tools only) or "nosend"
    # (no send tools). Built server-side from the panel's access rules, never from input.
    upstream_modes: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        # ``kind`` is authoritative; ``principal_id`` can never contradict it.
        if self.kind == "owner":
            if self.principal_id not in ("", OWNER_PRINCIPAL_ID):
                raise ValueError(f"owner principal_id must be {OWNER_PRINCIPAL_ID!r}")
            object.__setattr__(self, "principal_id", OWNER_PRINCIPAL_ID)
        elif self.kind == "guest":
            if self.principal_id in ("", OWNER_PRINCIPAL_ID):
                # M1-era guest principals (no guest id yet): one id per connection.
                object.__setattr__(self, "principal_id",
                                   guest_principal_id(self.connection_id))
            rest = self.principal_id.removeprefix(GUEST_PREFIX)
            if rest == self.principal_id:
                raise ValueError("guest principal_id must start with 'guest:'")
            UUID(rest)  # raises ValueError on garbage
        else:
            raise ValueError(f"unknown principal kind {self.kind!r}")

    @property
    def is_owner(self) -> bool:
        return self.kind == "owner"

    @property
    def is_guest(self) -> bool:
        return self.kind == "guest"

    @property
    def verified_family(self) -> ClientFamily | None:
        """The family usable as a permission subject, or None when unverified (IMP-2)."""
        return self.client_family if self.client_verified else None

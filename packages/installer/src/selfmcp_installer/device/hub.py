"""What the migration, device and client phases need from the provisioned server.

``HubApi`` is the installer's view of the owner-authenticated installer endpoints (the HTTP
client and the server routes are not here: see the ADR "needed shared changes"). Every call
takes the ``OwnerSession`` the wizard obtained in phase 5 (owner password + passkey or TOTP),
which is how "issued only by owner-auth flows" (ADR 0020 #30) holds for the installer: there
is no call that issues a device token without one.

Tokens come back as ``IssuedToken`` with the server's own statement of scope set and device
binding; ``check_binding`` refuses a token that is not bound to the device just registered
or whose scopes are not what was asked for.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import SecretStr

from selfmcp_core.contracts.devices import DEVICE_FACTS_SCOPES
from selfmcp_installer.contracts.types import ClientId

TokenPurpose = Literal["helper", "verify", "local_client"]
FactValues = Mapping[str, Sequence[str] | str]


class HubError(RuntimeError):
    """The server refused or failed; ``str(e)`` is plain text for the wizard."""


class HubUnavailable(HubError):
    """The server cannot be reached, does not offer the API, or the sign-in is gone: the
    next item would fail the same way, so a loop over items stops here (the install
    pauses with Retry / Skip) instead of recording one problem per item."""


@dataclass(frozen=True)
class OwnerSession:
    """Proof the wizard holds an owner session (opaque to everything but ``HubApi``)."""

    session_id: str
    authenticated_at: datetime
    factor: Literal["passkey", "totp"]
    cookie: SecretStr = field(repr=False, default=SecretStr(""))


@dataclass(frozen=True)
class RegisteredDevice:
    id: UUID
    name: str
    accepted: int  # facts stored
    dropped: int  # facts the server refused (never echoed back)


@dataclass(frozen=True)
class IssuedToken:
    token: SecretStr = field(repr=False)
    connection_id: UUID
    device_id: UUID | None
    scopes: frozenset[str]
    purpose: TokenPurpose
    expires_at: datetime | None = None


@dataclass(frozen=True)
class ConnectionInfo:
    connection_id: UUID
    device_id: UUID | None
    client_family: str
    scopes: frozenset[str]
    device_kind: str = "computer"  # computer | account_surface | cloud_session
    last_call_at: datetime | None = None
    last_tool: str | None = None


class HubApi(Protocol):
    async def register_device(self, owner: OwnerSession, *, name: str, os: str,
                              facts: FactValues) -> RegisteredDevice:
        """Owner act: create a ``computer`` device with installer facts (source
        ``installer``)."""
        ...

    async def issue_token(self, owner: OwnerSession, *, device_id: UUID,
                          purpose: TokenPurpose, client: ClientId | None = None,
                          ttl_days: int = 365) -> IssuedToken:
        """``helper``: scope exactly ``device:facts``; ``verify``: short-lived read-only
        static token for the final check; ``local_client``: Local-mode client token. All
        bound to ``device_id``."""
        ...

    async def put_secret(self, owner: OwnerSession, *, title: str,
                         value: SecretStr, kind: str = "personal") -> str:
        """Store a vault item; return its reference (never the value). ``kind``:
        ``personal`` (a value moved out of a note: owner class, behind the vault lock) or
        ``connector`` (an MCP secret a connector draft names: bindable while locked)."""
        ...

    async def read_secret(self, owner: OwnerSession, ref: str) -> SecretStr:
        """Rollback only: the value of a vault item this install created."""
        ...

    async def create_draft(self, owner: OwnerSession, *, manifest: Mapping[str, Any],
                           secret_refs: Mapping[str, str], origin: str) -> str:
        """A connector draft for bulk review (ARCH §4.14 (5)); returns the draft id."""
        ...

    async def connections(self, owner: OwnerSession) -> Sequence[ConnectionInfo]:
        """The owner's live connections with their device binding and the last call each
        answered (tool name and time only)."""
        ...


EXPECTED_SCOPES: Mapping[TokenPurpose, frozenset[str] | None] = {
    "helper": DEVICE_FACTS_SCOPES,  # exactly, never more (ADR 0020 #30)
    "verify": None,  # read-only preset; checked as "no device:facts, not empty"
    "local_client": None,
}


def check_binding(tok: IssuedToken, device_id: UUID, purpose: TokenPurpose) -> IssuedToken:
    """Refuse a token not bound to ``device_id`` or with the wrong scope set."""
    if tok.device_id != device_id:
        raise HubError("the server issued a token that is not bound to this computer")
    if tok.purpose != purpose:
        raise HubError("the server issued a token for another purpose")
    want = EXPECTED_SCOPES[purpose]
    if want is not None and tok.scopes != want:
        raise HubError("the device helper token must have exactly the device:facts scope")
    if want is None and (not tok.scopes or tok.scopes & DEVICE_FACTS_SCOPES):
        raise HubError("a client token must not be a device helper token")
    return tok

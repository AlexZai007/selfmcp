"""Identity from the credential only (ARCH §5.5-5.6, IMP-1/2/6/9, fix F8/F10).

``DeviceAwareVerifier`` wraps the auth module's ``SelfTokenVerifier``: after the token is
verified it reads the connection's identity columns (``principal_id``, ``client_verified``,
``device_id``) and the device record, and puts the enriched ``Principal`` and a
``DeviceView`` snapshot into the token claims. Nothing the client sends is read here.
"""

from __future__ import annotations

import re
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from selfmcp_core.contracts.auth import GUEST_PREFIX, Principal
from selfmcp_core.contracts.devices import DEVICE_FACTS_SCOPES, DeviceView
from selfmcp_core.contracts.scopes import GIT

if TYPE_CHECKING:
    from selfmcp_server.auth.service import AuthService
    from selfmcp_server.auth.verifier import SelfTokenVerifier
    from selfmcp_server.devices.registry import ConnIdentity, DeviceRegistryExt

PRINCIPAL_CLAIM = "principal"
DEVICE_CLAIM = "device"
OTHER_DEVICES_CLAIM = "other_devices"
COMMIT_EMAIL = "noreply@selfmcp.invalid"

# Display names for client families: fixed strings, never the client-chosen label (IMP-6).
FAMILY_NAMES = {"claude-code": "Claude Code", "claude-web": "claude.ai", "codex": "Codex",
                "other": "an MCP client"}


def client_display(p: Principal) -> str:
    name = FAMILY_NAMES.get(p.client_family, FAMILY_NAMES["other"])
    if p.client_family != "other" and not p.client_verified:
        return f"a client that calls itself {name} (unverified)"
    return name


def is_facts_only(scopes: frozenset[str] | set[str]) -> bool:
    return frozenset(scopes) == DEVICE_FACTS_SCOPES


def is_git_only(scopes: frozenset[str] | set[str]) -> bool:
    return frozenset(scopes) == {GIT}


def enrich(p: Principal, ident: ConnIdentity | None,
           device: DeviceView | None) -> Principal:
    """Principal with the v3 fields from the connection row. Static tokens are owner-issued
    on the server CLI, so their family is owner-chosen and counts as verified."""
    verified = p.token_kind == "static" or bool(ident and ident.client_verified)  # noqa: S105
    out = replace(p, client_verified=verified,
                  device_id=device.id if device is not None else None)
    if ident is not None and ident.principal_id.startswith(GUEST_PREFIX):
        out = replace(out, kind="guest", principal_id=ident.principal_id)
    return out


class DeviceAwareVerifier:
    """SDK ``TokenVerifier``. ``allow_facts_only=False`` (the MCP front) refuses tokens whose
    only scope is ``device:facts``: the helper token is for ``/api/device/facts`` only.
    ``allow_guests=False`` (every owner surface) refuses guest credentials: guests have
    their own surface ``/s/<token>`` (M7, IMP-10). ``allow_git=False`` (everything but the
    notes git remote) refuses tokens whose scope set is exactly ``{git}`` (ADR 0053 #7):
    that token sits in a git client's config and belongs to ``/git/notes.git`` only."""

    def __init__(self, inner: SelfTokenVerifier, registry: DeviceRegistryExt, *,
                 allow_facts_only: bool = False, allow_guests: bool = False,
                 allow_git: bool = False, others_ttl_s: float = 5.0) -> None:
        self.inner = inner
        self.registry = registry
        self.allow_facts_only = allow_facts_only
        self.allow_guests = allow_guests
        self.allow_git = allow_git
        self.others_ttl_s = others_ttl_s
        self._others: tuple[float, list[DeviceView]] | None = None

    @property
    def service(self) -> AuthService:  # ``protect()`` reads ``verifier.service``
        return self.inner.service

    async def _other_devices(self) -> list[DeviceView]:
        now = time.monotonic()
        if self._others is None or now - self._others[0] > self.others_ttl_s:
            self._others = (now, list(await self.registry.list("owner")))
        return self._others[1]

    async def resolve(self, p: Principal) -> tuple[Principal, DeviceView | None] | None:
        """Enriched principal + device, or None when the credential must be refused."""
        ident = await self.registry.connection_identity(p.connection_id)
        device_id = (ident.device_id if ident is not None and ident.device_id is not None
                     else p.device_id)
        device = await self.registry.get(device_id) if device_id is not None else None
        if device is not None and device.revoked:
            return None  # IMP-9: a revoked device's tokens stop working at once
        if device is not None and device.principal_id != (
                ident.principal_id if ident is not None else "owner"):
            device = None  # never attach another principal's device
        # No device row (legacy M1 token): "device unknown".
        return enrich(p, ident, device), device

    def for_git(self) -> DeviceAwareVerifier:
        """Same checks, but a ``{git}`` token passes (the notes git remote only)."""
        return DeviceAwareVerifier(self.inner, self.registry,
                                   allow_facts_only=self.allow_facts_only,
                                   allow_guests=self.allow_guests, allow_git=True,
                                   others_ttl_s=self.others_ttl_s)

    async def verify_token(self, token: str) -> AccessToken | None:
        at = await self.inner.verify_token(token)
        if at is None or not at.claims:
            return None
        p = at.claims.get(PRINCIPAL_CLAIM)
        if not isinstance(p, Principal):
            return None
        if is_facts_only(p.scopes) and not self.allow_facts_only:
            return None
        if is_git_only(p.scopes) and not self.allow_git:
            return None
        got = await self.resolve(p)
        if got is None:
            return None
        principal, device = got
        if principal.is_guest and not self.allow_guests:
            return None
        claims: dict[str, Any] = {**at.claims, PRINCIPAL_CLAIM: principal,
                                  DEVICE_CLAIM: device}
        if principal.is_owner and not is_facts_only(p.scopes):
            claims[OTHER_DEVICES_CLAIM] = [d for d in await self._other_devices()
                                           if device is None or d.id != device.id]
        return at.model_copy(update={"claims": claims})

    async def principal(self, token: str) -> Principal | None:
        at = await self.verify_token(token)
        value = at.claims.get(PRINCIPAL_CLAIM) if at and at.claims else None
        return value if isinstance(value, Principal) else None


def device_from_token(token: AccessToken | None = None) -> DeviceView | None:
    """Device snapshot of the current request's verified token (None = device unknown)."""
    token = token if token is not None else get_access_token()
    value = token.claims.get(DEVICE_CLAIM) if token is not None and token.claims else None
    return value if isinstance(value, DeviceView) else None


def other_devices_from_token(token: AccessToken | None = None) -> list[DeviceView]:
    token = token if token is not None else get_access_token()
    value = token.claims.get(OTHER_DEVICES_CLAIM) if token and token.claims else None
    return [d for d in value if isinstance(d, DeviceView)] if isinstance(value, list) else []


_UNSAFE = re.compile(r"[<>\x00-\x1f\x7f]+")


def commit_author(p: Principal, device: DeviceView | None) -> str:
    """Git author from the credential (ARCH §8.5, IMP-5/IMP-10): never the client label,
    never text from content. ``owner via Claude Code on work-laptop <noreply@...>``."""
    if p.is_guest:
        return f"{p.principal_id} via SelfMCP <{COMMIT_EMAIL}>"
    name = FAMILY_NAMES.get(p.client_family, "") if p.client_family != "other" else ""
    client = (name or "MCP client") if p.client_verified else "unverified client"
    where = f" on {_UNSAFE.sub(' ', device.name).strip()}" if device is not None else (
        " on unknown device")
    return f"owner via {client}{where} <{COMMIT_EMAIL}>"

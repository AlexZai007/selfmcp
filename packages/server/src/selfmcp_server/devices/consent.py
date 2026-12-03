"""Consent-page logic for devices and identity (ARCH §5.1, §5.5; ADR 0020 #27-#32, ADR 0021).

- Preset pre-selection: Full assistant for known official apps with a strong owner login,
  Read-only otherwise (setting ``SELFMCP_CONSENT_DEFAULT_POLICY``).
- Device picker with **no default**: an existing device id or a new name must be chosen.
- A second consent for the same device x client warns and lists, never revokes (#31).
- "Trust this connection as Codex" binds the connection id, not the family (#32).
- Pending bindings carry the picker answer from consent to the token exchange: the
  connection id is derived from the code hash (``auth.service.connection_id_for_code``).
"""

from __future__ import annotations

import ipaddress
import re
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from selfmcp_core.contracts.devices import DeviceChoice, DeviceView
from selfmcp_core.contracts.types import DeviceKind
from selfmcp_server.devices.config import ConsentSettings, LoginFactor
from selfmcp_server.devices.registry import (
    ACCOUNT_SURFACE_NAME,
    ConnIdentity,
    DeviceError,
    DeviceRegistryExt,
)

if TYPE_CHECKING:
    from selfmcp_server.auth.clients import ClientInfo

NEW_KINDS: tuple[DeviceKind, ...] = ("computer", "cloud_session", "account_surface")
TRUSTABLE_FAMILIES = ("codex",)  # ADR 0020 #32: only Codex registers by DCR + loopback
_UA_SAFE = re.compile(r"[^\x20-\x7e]")
_LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7"))


class ChoiceError(ValueError):
    pass


def is_official_app(client: ClientInfo, settings: ConsentSettings) -> bool:
    """Genuine app (verified CIMD host or the claude.ai callback) of a known family.
    It says "the app is genuine", not "this is the owner's own app" (ARCH §5.1)."""
    return client.verified and client.family in settings.official_families


def default_preset(client: ClientInfo, factor: LoginFactor,
                   settings: ConsentSettings) -> str:
    """ADR 0021: Full assistant only for official apps with a strong login factor."""
    if settings.default_policy == "read_only":
        return "read-only"
    if is_official_app(client, settings) and factor in settings.full_factors:
        return "full"
    return "read-only"


def can_trust_as(client: ClientInfo) -> str | None:
    """Family the owner may vouch for on this consent ("trust this connection as Codex")."""
    if client.verified or client.kind != "dcr" or client.family not in TRUSTABLE_FAMILIES:
        return None
    return client.family


def parse_choice(form: Mapping[str, str]) -> DeviceChoice:
    """``device`` = ``<uuid>`` | ``new``; ``new`` needs ``device_name`` (+ ``device_kind``).
    Nothing chosen is an error: the picker has no default (ADR 0020 #28)."""
    raw = (form.get("device") or "").strip()
    if not raw:
        raise ChoiceError("Choose which device this connection is for.")
    if raw == "new":
        name = (form.get("device_name") or "").strip()
        kind = (form.get("device_kind") or "computer").strip()
        if not name:
            raise ChoiceError("Enter a name for the new device.")
        if kind not in NEW_KINDS:
            raise ChoiceError("Invalid device kind.")
        return DeviceChoice(new_name=name, new_kind=kind)  # type: ignore[arg-type]
    try:
        return DeviceChoice(device_id=uuid.UUID(raw))
    except ValueError as exc:
        raise ChoiceError("Invalid device choice.") from exc


async def resolve_choice(registry: DeviceRegistryExt, choice: DeviceChoice, *,
                         approved_by: str) -> DeviceView:
    """Existing owner device (not revoked) or a new one. Call only after the owner
    authenticated on this request (IMP-4)."""
    if choice.device_id is not None:
        d = await registry.get(choice.device_id)
        if d is None or d.revoked or d.principal_id != "owner":
            raise ChoiceError("That device is not available. Choose another one.")
        return d
    assert choice.new_name is not None
    try:
        return await registry.add(principal_id="owner", name=choice.new_name,
                                  kind=choice.new_kind, approved_by=approved_by)
    except DeviceError as exc:
        raise ChoiceError(str(exc)) from exc


@dataclass(frozen=True)
class DeviceOption:
    id: str
    name: str
    kind: str
    last_client: str           # last-used client label on this device (owner-set data)
    same_client: tuple[str, ...]  # labels of active connections of THIS client on it


@dataclass(frozen=True)
class PickerModel:
    options: tuple[DeviceOption, ...]
    existing: tuple[str, ...]    # active connections of this client (any device)
    suggest_account: bool        # claude.ai: offer "claude.ai account"


async def picker_model(registry: DeviceRegistryExt, client: ClientInfo) -> PickerModel:
    devices = list(await registry.list("owner"))
    conns = [c for c in await registry.connections() if not c.revoked]
    opts = []
    for d in devices:
        mine = [c for c in conns if c.device_id == d.id]
        last = max(mine, key=lambda c: c.last_used_at or c.created_at, default=None)
        same = tuple(c.label for c in mine if c.oauth_client_id == client.rec_id)
        opts.append(DeviceOption(id=str(d.id), name=d.name, kind=d.kind,
                                 last_client=last.label if last else "", same_client=same))
    existing = tuple(c.label for c in conns if c.oauth_client_id == client.rec_id)
    has_account = any(d.kind == "account_surface" for d in devices)
    return PickerModel(options=tuple(opts), existing=existing,
                       suggest_account=client.family == "claude-web" and not has_account)


def account_surface_name() -> str:
    return ACCOUNT_SURFACE_NAME


@dataclass(frozen=True)
class RequestInfo:
    """Shown next to the consent so the owner can spot a request they did not start."""

    ip: str
    country: str
    user_agent: str


def country_of(ip: str, lookup: Callable[[str], str | None] | None = None) -> str:
    """Country of the request IP. No GeoIP database ships in M2a (no new dependency), so
    public addresses show "unknown" unless a lookup is plugged in."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if addr.is_loopback or addr.is_link_local or any(addr in n for n in _LOCAL_NETS):
        return "local network"
    got = lookup(ip) if lookup is not None else None
    return got if got and re.fullmatch(r"[A-Za-z][A-Za-z .'-]{1,40}", got) else "unknown"


def request_info(ip: str, user_agent: str | None,
                 lookup: Callable[[str], str | None] | None = None) -> RequestInfo:
    ua = _UA_SAFE.sub("", user_agent or "")[:160] or "not sent"
    return RequestInfo(ip=ip, country=country_of(ip, lookup), user_agent=ua)


# ---------------------------------------------------------------- pending bindings
@dataclass
class PendingBindings:
    """Consent answer kept until the code is exchanged (code TTL 60 s). One app worker in
    alpha (ARCH §5.7), so process memory is enough; a restart in between leaves the new
    connection with "device unknown" (safe: devices grant nothing)."""

    ttl_s: float = 300.0
    _items: dict[uuid.UUID, tuple[float, ConnIdentity]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def put(self, conn_id: uuid.UUID, ident: ConnIdentity) -> None:
        now = time.monotonic()
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if now - v[0] < self.ttl_s}
            self._items[conn_id] = (now, ident)

    def pop(self, conn_id: uuid.UUID) -> ConnIdentity | None:
        with self._lock:
            got = self._items.pop(conn_id, None)
        if got is None or time.monotonic() - got[0] >= self.ttl_s:
            return None
        return got[1]


@dataclass
class UsedBlobs:
    """Single use of the signed step-2 ``auth`` blob: one consent, one code."""

    ttl_s: float = 900.0
    _seen: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def first_use(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._seen = {k: t for k, t in self._seen.items() if now - t < self.ttl_s}
            if key in self._seen:
                return False
            self._seen[key] = now
            return True


@dataclass
class ConsentDevices:
    """What ``auth/routes.py`` needs from this module, attached per ``AuthService``."""

    registry: DeviceRegistryExt
    settings: ConsentSettings = field(default_factory=ConsentSettings)
    pending: PendingBindings = field(default_factory=PendingBindings)
    used: UsedBlobs = field(default_factory=UsedBlobs)
    country_lookup: Callable[[str], str | None] | None = None

    async def complete(self, conn_id: uuid.UUID) -> bool:
        ident = self.pending.pop(conn_id)
        if ident is None:
            return False
        return await self.registry.bind_connection(conn_id, ident)


_attached: weakref.WeakKeyDictionary[Any, ConsentDevices] = weakref.WeakKeyDictionary()


def attach(svc: Any, devices: ConsentDevices) -> None:
    _attached[svc] = devices


def consent_devices(svc: Any) -> ConsentDevices | None:
    """Devices attached to an ``AuthService`` (None: devices module not registered)."""
    return _attached.get(svc)

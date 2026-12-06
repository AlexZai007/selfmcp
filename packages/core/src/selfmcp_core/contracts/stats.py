"""Minimal usage statistics: the payload schema, buckets, the send rule and the relay's
acceptance check (PLAN M6; ARCH §12.2, S23, §22 D5; ADR 0002 Q4; ADR 0074).

Pure. Every field is a closed set or a coarse bucket, so the relay can refuse anything
that is not exactly this shape: a bug on the server side cannot widen what leaves it.
The field names equal ``selfmcp_installer.wizard.statistics.PAYLOAD_FIELDS`` (the wizard
disclosure); a test pins that.

Two kinds of report (ADR 0105): the daily payload (``STATS_FIELDS``, a ``daily_id`` that
changes every UTC day) and the hourly heartbeat (``HEARTBEAT_FIELDS``, a random
``install_id`` the owner can rotate), which lets the project count installs, daily and
monthly active installs and installs online now. Nothing is sent before the wizard choice,
nothing while ``SELFMCP_TELEMETRY=0``, nothing while the endpoint is set to empty.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from selfmcp_core.contracts.types import ClientFamily

STATS_FIELDS: tuple[str, ...] = (
    "version", "os_bucket", "ram_bucket", "mode", "client_family_buckets", "modules",
    "error_kinds", "health_counters", "catalog_ids_allow_listed", "daily_id")
RELAY_PATH = "/v1/stats"
RELAY_MAX_BYTES = 4096
SEND_EVERY_DAYS = 1
# The project's collector (ADR 0105). ``SELFMCP_TELEMETRY_ENDPOINT`` overrides it; an
# empty value turns sending off like ``SELFMCP_TELEMETRY=0``.
DEFAULT_ENDPOINT = "https://selfmcp.dev"
HEARTBEAT_PATH = "/v1/heartbeat"
HEARTBEAT_MAX_BYTES = 1024
HEARTBEAT_FIELDS: tuple[str, ...] = (
    "install_id", "version", "mode", "active_clients", "client_families", "calls",
    "connectors")

Bucket = Literal["0", "1-10", "11-100", "100+"]
BUCKETS: tuple[Bucket, ...] = ("0", "1-10", "11-100", "100+")
OsBucket = Literal["linux", "macos", "windows", "other"]
OS_BUCKETS: tuple[OsBucket, ...] = ("linux", "macos", "windows", "other")
RamBucket = Literal["<2G", "2-4G", "4-8G", "8G+"]
RAM_BUCKETS: tuple[RamBucket, ...] = ("<2G", "2-4G", "4-8G", "8G+")
DeployMode = Literal["cloud", "local"]
CLIENT_FAMILIES: tuple[ClientFamily, ...] = ("claude-code", "claude-web", "codex", "other")
# Built-in modules by short name (never a connector the owner added).
BUILTIN_MODULES: tuple[str, ...] = (
    "notes", "skills", "profile", "vault", "outbox", "files", "approvals", "telegram",
    "mail", "deploy", "spaces", "fed", "analytics")
ERROR_KINDS: tuple[str, ...] = (
    "error", "denied", "timeout", "hallucinated", "quarantined", "vault_locked",
    "upstream_down", "maintenance")
HEALTH_COUNTERS: tuple[str, ...] = (
    "hallucinated_calls", "auto_fixes", "zero_result_searches", "expired_drafts")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?(?:\.dev[0-9]+)?$")
CATALOG_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
DAILY_ID_RE = re.compile(r"^[0-9a-f]{32}$")
INSTALL_ID_RE = DAILY_ID_RE
HeartbeatMode = Literal["cloud", "local", "cloud-tenant"]
HEARTBEAT_MODES: tuple[HeartbeatMode, ...] = ("cloud", "local", "cloud-tenant")
# AI clients that used the server in the last hour
ActiveBucket = Literal["0", "1", "2-3", "4+"]
ACTIVE_BUCKETS: tuple[ActiveBucket, ...] = ("0", "1", "2-3", "4+")
# connectors installed (catalog or the owner's own: only the count)
ConnectorBucket = Literal["0", "1-2", "3-5", "6-10", "11+"]
CONNECTOR_BUCKETS: tuple[ConnectorBucket, ...] = ("0", "1-2", "3-5", "6-10", "11+")
MAX_CATALOG_IDS = 50


class PayloadError(ValueError):
    pass


def bucket(n: int) -> Bucket:
    if n <= 0:
        return "0"
    if n <= 10:
        return "1-10"
    if n <= 100:
        return "11-100"
    return "100+"


def ram_bucket(mb: int) -> RamBucket:
    if mb < 2048 - 128:  # a "2 GB" VPS reports a little under 2048 MiB
        return "<2G"
    if mb < 4096 - 128:
        return "2-4G"
    if mb < 8192 - 256:
        return "4-8G"
    return "8G+"


def os_bucket(platform: str) -> OsBucket:
    p = platform.lower()
    if p.startswith("linux"):
        return "linux"
    if p in ("darwin", "macos"):
        return "macos"
    if p.startswith(("win", "cygwin")):
        return "windows"
    return "other"


@dataclass(frozen=True)
class StatsPayload:
    version: str
    os_bucket: OsBucket
    ram_bucket: RamBucket
    mode: DeployMode
    client_family_buckets: Mapping[str, Bucket]
    modules: tuple[str, ...]
    error_kinds: Mapping[str, Bucket]
    health_counters: Mapping[str, Bucket]
    catalog_ids_allow_listed: tuple[str, ...]
    daily_id: str

    def to_json(self) -> dict[str, Any]:
        return {"version": self.version, "os_bucket": self.os_bucket,
                "ram_bucket": self.ram_bucket, "mode": self.mode,
                "client_family_buckets": dict(sorted(self.client_family_buckets.items())),
                "modules": sorted(self.modules),
                "error_kinds": dict(sorted(self.error_kinds.items())),
                "health_counters": dict(sorted(self.health_counters.items())),
                "catalog_ids_allow_listed": sorted(self.catalog_ids_allow_listed),
                "daily_id": self.daily_id}

    def to_bytes(self) -> bytes:
        """Exactly what is sent and what the panel shows ("last payload, verbatim")."""
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class StatsInputs:
    """Raw counts the server gathers; ``build_payload`` turns them into buckets."""

    version: str
    platform: str
    ram_mb: int
    mode: DeployMode
    clients_by_family: Mapping[str, int] = field(default_factory=dict)
    modules_on: Iterable[str] = ()
    errors_by_kind: Mapping[str, int] = field(default_factory=dict)
    health: Mapping[str, int] = field(default_factory=dict)
    catalog_ids_installed: Iterable[str] = ()


def new_daily_id() -> str:
    return secrets.token_hex(16)


@dataclass(frozen=True)
class DailyId:
    """A random id that lives for one UTC day, then a fresh one: no install id, and two
    days cannot be linked. Kept in memory/settings for the day only."""

    day: date
    value: str

    def for_day(self, today: date) -> DailyId:
        return self if today == self.day else DailyId(today, new_daily_id())


def build_payload(inp: StatsInputs, allow_list: Iterable[str], daily_id: str) -> StatsPayload:
    allowed = set(allow_list)
    return validate_payload(StatsPayload(
        version=inp.version, os_bucket=os_bucket(inp.platform),
        ram_bucket=ram_bucket(inp.ram_mb), mode=inp.mode,
        client_family_buckets={f: bucket(int(inp.clients_by_family.get(f, 0)))
                               for f in CLIENT_FAMILIES},
        modules=tuple(sorted({m for m in inp.modules_on if m in BUILTIN_MODULES})),
        error_kinds={k: bucket(int(v)) for k, v in inp.errors_by_kind.items()
                     if k in ERROR_KINDS and v > 0},
        health_counters={k: bucket(int(inp.health.get(k, 0))) for k in HEALTH_COUNTERS},
        catalog_ids_allow_listed=tuple(sorted(
            {c for c in inp.catalog_ids_installed if c in allowed}))[:MAX_CATALOG_IDS],
        daily_id=daily_id).to_json())


def _bucket_map(v: object, keys: tuple[str, ...], name: str) -> dict[str, Bucket]:
    if not isinstance(v, dict):
        raise PayloadError(f"{name} must be an object")
    for k, b in v.items():
        if k not in keys or b not in BUCKETS:
            raise PayloadError(f"{name}: {str(k)[:32]!r} is not allowed")
    return dict(v)


def validate_payload(d: Mapping[str, Any]) -> StatsPayload:
    """The relay's and the sender's one check: exact keys, closed values, size cap."""
    if set(d) != set(STATS_FIELDS):
        raise PayloadError("payload keys differ from the published schema")
    if not isinstance(d["version"], str) or not VERSION_RE.fullmatch(d["version"]):
        raise PayloadError("version")
    if d["os_bucket"] not in OS_BUCKETS or d["ram_bucket"] not in RAM_BUCKETS:
        raise PayloadError("os/ram bucket")
    if d["mode"] not in ("cloud", "local"):
        raise PayloadError("mode")
    mods = d["modules"]
    if not isinstance(mods, list) or any(m not in BUILTIN_MODULES for m in mods) \
            or len(set(mods)) != len(mods):
        raise PayloadError("modules")
    cats = d["catalog_ids_allow_listed"]
    if not isinstance(cats, list) or len(cats) > MAX_CATALOG_IDS or any(
            not isinstance(c, str) or not CATALOG_ID_RE.fullmatch(c) for c in cats):
        raise PayloadError("catalog_ids_allow_listed")
    if not isinstance(d["daily_id"], str) or not DAILY_ID_RE.fullmatch(d["daily_id"]):
        raise PayloadError("daily_id")
    p = StatsPayload(
        version=d["version"], os_bucket=d["os_bucket"], ram_bucket=d["ram_bucket"],
        mode=d["mode"],
        client_family_buckets=_bucket_map(d["client_family_buckets"], CLIENT_FAMILIES,
                                          "client_family_buckets"),
        modules=tuple(mods),
        error_kinds=_bucket_map(d["error_kinds"], ERROR_KINDS, "error_kinds"),
        health_counters=_bucket_map(d["health_counters"], HEALTH_COUNTERS,
                                    "health_counters"),
        catalog_ids_allow_listed=tuple(cats), daily_id=d["daily_id"])
    if len(p.to_bytes()) > RELAY_MAX_BYTES:
        raise PayloadError("payload too large")
    return p


def parse_relay_body(body: bytes, allow_list: Iterable[str] | None = None) -> StatsPayload:
    """What the relay accepts. With an allow-list, unknown catalog ids are refused too."""
    if len(body) > RELAY_MAX_BYTES:
        raise PayloadError("payload too large")
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise PayloadError("not JSON") from e
    if not isinstance(d, dict):
        raise PayloadError("not an object")
    p = validate_payload(d)
    if allow_list is not None and set(p.catalog_ids_allow_listed) - set(allow_list):
        raise PayloadError("catalog id outside the published allow-list")
    return p


def stats_enabled(wizard_choice: bool | None, env_enabled: bool,
                  endpoint: str | None) -> bool:
    """On by default (REQ, opt-out) but never before the wizard choice (S23), never with
    ``SELFMCP_TELEMETRY=0`` and never without an endpoint (ADR 0002 Q4)."""
    return wizard_choice is True and env_enabled and bool(endpoint)


# ---------------------------------------------------------------- heartbeat (ADR 0105)

def active_bucket(n: int) -> ActiveBucket:
    if n <= 0:
        return "0"
    if n == 1:
        return "1"
    return "2-3" if n <= 3 else "4+"


def connector_bucket(n: int) -> ConnectorBucket:
    if n <= 0:
        return "0"
    if n <= 2:
        return "1-2"
    if n <= 5:
        return "3-5"
    return "6-10" if n <= 10 else "11+"


def new_install_id() -> str:
    """128 random bits; derived from nothing (no host, address, owner or time)."""
    return secrets.token_hex(16)


@dataclass(frozen=True)
class Heartbeat:
    install_id: str
    version: str
    mode: HeartbeatMode
    active_clients: ActiveBucket
    client_families: tuple[str, ...]
    calls: Bucket
    connectors: ConnectorBucket

    def to_json(self) -> dict[str, Any]:
        return {"install_id": self.install_id, "version": self.version, "mode": self.mode,
                "active_clients": self.active_clients,
                "client_families": sorted(self.client_families), "calls": self.calls,
                "connectors": self.connectors}

    def to_bytes(self) -> bytes:
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class HeartbeatInputs:
    """Raw counts of the last hour; ``build_heartbeat`` buckets them."""

    version: str
    mode: HeartbeatMode
    active_clients: int = 0
    families_used: Iterable[str] = ()
    calls: int = 0
    connectors: int = 0


def build_heartbeat(inp: HeartbeatInputs, install_id: str) -> Heartbeat:
    fams = {f if f in CLIENT_FAMILIES else "other" for f in inp.families_used}
    return validate_heartbeat(Heartbeat(
        install_id=install_id, version=inp.version, mode=inp.mode,
        active_clients=active_bucket(int(inp.active_clients)),
        client_families=tuple(sorted(fams)), calls=bucket(int(inp.calls)),
        connectors=connector_bucket(int(inp.connectors))).to_json())


def validate_heartbeat(d: Mapping[str, Any]) -> Heartbeat:
    """The collector's and the sender's one check: exact keys, closed values."""
    if set(d) != set(HEARTBEAT_FIELDS):
        raise PayloadError("heartbeat keys differ from the published schema")
    if not isinstance(d["install_id"], str) or not INSTALL_ID_RE.fullmatch(d["install_id"]):
        raise PayloadError("install_id")
    if not isinstance(d["version"], str) or not VERSION_RE.fullmatch(d["version"]):
        raise PayloadError("version")
    if d["mode"] not in HEARTBEAT_MODES:
        raise PayloadError("mode")
    if d["active_clients"] not in ACTIVE_BUCKETS or d["calls"] not in BUCKETS \
            or d["connectors"] not in CONNECTOR_BUCKETS:
        raise PayloadError("bucket")
    fams = d["client_families"]
    if not isinstance(fams, list) or any(f not in CLIENT_FAMILIES for f in fams) \
            or len(set(fams)) != len(fams):
        raise PayloadError("client_families")
    return Heartbeat(install_id=d["install_id"], version=d["version"], mode=d["mode"],
                     active_clients=d["active_clients"], client_families=tuple(fams),
                     calls=d["calls"], connectors=d["connectors"])


def parse_heartbeat_body(body: bytes) -> Heartbeat:
    if len(body) > HEARTBEAT_MAX_BYTES:
        raise PayloadError("heartbeat too large")
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise PayloadError("not JSON") from e
    if not isinstance(d, dict):
        raise PayloadError("not an object")
    return validate_heartbeat(d)


# Headers the relay forwards to the collector; everything else (IP, forwarded-for,
# user agent, cookies) is dropped and never logged.
RELAY_FORWARD_HEADERS: frozenset[str] = frozenset({"content-type"})

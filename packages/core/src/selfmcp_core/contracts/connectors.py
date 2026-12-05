"""Connectors: manifest surface, connector vs instance, setup, secret outputs, events
(fix F11; ARCH §4, ADR 0017, ADR 0020).

Pure types and pure validators only. The pydantic manifest model lives in
``selfmcp_core.connectors.manifest`` (WS-C1) and satisfies ``ConnectorManifest``
structurally; the registry, setup driver and event collector live in
``selfmcp_server.connectors`` (WS-C3).
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import UUID

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.types import (
    AuthKind,
    EgressMode,
    InputChannel,
    InstanceCardinality,
    InstanceState,
    Placement,
    RunMode,
    SourceKind,
    Transport,
    Trust,
)

# ------------------------------------------------------------------ reserved names
# The whole ``__`` prefix is reserved (ADR 0020 #40): never catalogued, never client-callable.
RESERVED_PREFIX = "__"
RESERVED_TOOLS = ("__setup", "__health", "__notify")
RESERVED_BRIDGE_MESSAGES = ("emit", "secret_update")


def is_reserved_tool(name: str) -> bool:
    return name.startswith(RESERVED_PREFIX)


# ------------------------------------------------------------------ manifest surface
# Read-only views of what core needs from an approved manifest. Trust is NOT here: it is
# derived from the source (ARCH §4.4a) and any trust key in a manifest is rejected.

class ManifestSource(Protocol):
    @property
    def kind(self) -> SourceKind: ...


class ManifestSecretSlot(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def required(self) -> bool: ...
    @property
    def output(self) -> bool: ...  # written back by setup / ``secret_update`` (ARCH §4.5)


class ManifestAuth(Protocol):
    @property
    def kind(self) -> AuthKind: ...


class ManifestRun(Protocol):
    @property
    def mode(self) -> RunMode: ...


class ManifestNetwork(Protocol):
    @property
    def egress(self) -> EgressMode: ...


class ManifestEvent(Protocol):
    @property
    def type(self) -> str: ...
    @property
    def sensitive(self) -> bool: ...


class ConnectorManifest(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def instances(self) -> InstanceCardinality: ...
    @property
    def source(self) -> ManifestSource: ...
    @property
    def transport(self) -> Transport: ...
    @property
    def secrets(self) -> Sequence[ManifestSecretSlot]: ...
    @property
    def auth(self) -> Sequence[ManifestAuth]: ...  # alternatives, first matching `when` wins
    @property
    def run(self) -> ManifestRun: ...
    @property
    def network(self) -> ManifestNetwork: ...
    @property
    def events(self) -> Sequence[ManifestEvent]: ...
    @property
    def provides(self) -> Sequence[str]: ...
    @property
    def help_hosts(self) -> Sequence[str]: ...
    @property
    def placement(self) -> Placement: ...


def output_slots(manifest: ConnectorManifest) -> frozenset[str]:
    return frozenset(s.name for s in manifest.secrets if s.output)


def event_types(manifest: ConnectorManifest) -> frozenset[str]:
    return frozenset(e.type for e in manifest.events)


# ------------------------------------------------------------------ trust input
# Facts core observed about where an artifact came from; ``derive_trust`` (WS-C1) maps
# them to ``Trust``. Nothing in here is read from the manifest.
OriginKind = Literal["image", "catalog", "registry", "paste", "git", "upload", "ai"]


@dataclass(frozen=True)
class SourceOrigin:
    kind: OriginKind
    path: str | None = None  # image path (/app/connectors/<id>) or catalog file
    digest: str | None = None  # tarball sha256 / image digest / commit / lockfile hash
    channel: InputChannel = "owner"
    # ``connectors.manifest_hash`` of the manifest being installed. Set by core (the
    # registry overwrites whatever a caller passed); curated trust needs it to equal the
    # shipped catalog manifest's hash (ADR 0020 #2).
    manifest_hash: str | None = None


# ------------------------------------------------------------------ connector vs instance

@dataclass(frozen=True)
class ConnectorRecord:
    """Approved manifest + pinned artifact + derived trust (``connector`` row, ARCH §4.2a)."""

    id: str
    trust: Trust
    source_kind: SourceKind
    manifest_hash: str
    artifact_digest: str | None = None
    catalog_id: str | None = None
    manifest_json: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InstanceRecord:
    """One configured use of a connector (``upstream`` row)."""

    id: str  # upstream id
    connector_id: str
    ns: str  # e.g. work_inbox; <= 12 chars
    title: str  # shown on search hits and draft pages
    state: InstanceState
    trust: Trust
    config: Mapping[str, Any] = field(default_factory=dict)
    notify_enabled: bool = False
    notify_previews: bool = False
    account_label: str | None = None
    last_error: str | None = None  # always scrubbed


UpdateStatus = Literal["pending", "approved", "rejected", "superseded"]


@dataclass(frozen=True)
class UpdateProposal:
    """Artifact/manifest/tool-definition change waiting for the owner (ARCH §4.4)."""

    id: UUID
    connector_id: str
    from_digest: str | None
    to_digest: str
    diff: Mapping[str, Any]
    status: UpdateStatus = "pending"


class ConnectorError(Exception):
    code = "connector_error"


class ManifestRejected(ConnectorError):
    code = "manifest_rejected"


class InstanceLimit(ConnectorError):
    """``instances: single`` already has an instance."""

    code = "instance_limit"


class BudgetExceeded(ConnectorError):
    """Service budget (``SELFMCP_SERVICE_BUDGET_MB``) would be exceeded; message has numbers."""

    code = "service_budget"


class QuotaExceeded(ConnectorError):
    """``connect`` drafts 10/h per connection, install queue 3 (ADR 0020 #36)."""

    code = "quota_exceeded"


class ConnectorRegistry(Protocol):
    """Provided by ``selfmcp_server.connectors.registry`` (WS-C3). Fix F7: every install,
    including the M1 ``upstream add-remote`` alias, goes through ``install``."""

    async def install(self, manifest: ConnectorManifest, *, origin: SourceOrigin,
                      namespace: str | None = None,
                      config: Mapping[str, Any] | None = None) -> InstanceRecord: ...
    async def add_instance(self, connector_id: str, *, namespace: str,
                           title: str | None = None,
                           config: Mapping[str, Any] | None = None) -> InstanceRecord: ...
    async def connector(self, connector_id: str) -> ConnectorRecord | None: ...
    async def instance(self, instance_id: str) -> InstanceRecord | None: ...
    async def instances(self, *, connector_id: str | None = None) -> Sequence[InstanceRecord]: ...
    async def set_state(self, instance_id: str, state: InstanceState, *,
                        reason: str | None = None) -> InstanceRecord: ...
    async def remove(self, instance_id: str) -> None: ...  # volume -> server trash, verified


# ------------------------------------------------------------------ setup (ARCH §4.6)
SetupStatus = Literal["need_input", "done", "error"]
_STEP_ID = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_SETUP_TITLE = 200
MAX_SETUP_MESSAGE = 2000
MAX_RETRY_AFTER_S = 24 * 3600


@dataclass(frozen=True)
class SetupStep:
    id: str
    title: str
    message: str
    schema: Mapping[str, Any]  # elicitation form subset + ``format: password``
    sensitive: bool = False

    @property
    def has_password_field(self) -> bool:
        props = self.schema.get("properties", {})
        return isinstance(props, Mapping) and any(
            isinstance(p, Mapping) and p.get("format") == "password" for p in props.values())

    @property
    def is_sensitive(self) -> bool:
        """Sensitive steps render only on the setup page, never as form elicitation."""
        return self.sensitive or self.has_password_field


@dataclass(frozen=True)
class SetupResult:
    status: SetupStatus
    step: SetupStep | None = None
    retry_after_s: int | None = None
    account_label: str | None = None
    # Never printed: values are secrets until core vaults and scrubs them.
    secret_outputs: Mapping[str, str] = field(default_factory=dict, repr=False)
    message: str | None = None
    restart: bool = False


def _text(d: Mapping[str, Any], key: str, cap: int, *, required: bool = True) -> str | None:
    v = d.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or (required and not v.strip()):
        raise ValueError(f"setup: {key} must be a non-empty string")
    if len(v) > cap:
        raise ValueError(f"setup: {key} longer than {cap}")
    return v


def parse_setup_result(raw: Any) -> SetupResult:
    """Strict shape check of a ``__setup`` ``structuredContent`` (the bridge is untrusted).

    Checks shape and sizes only. Callers still check output keys against the instance's
    declared output slots, the block list and ``help_hosts`` (WS-C3).
    """
    if not isinstance(raw, Mapping):
        raise ValueError("setup: result must be an object")
    status = raw.get("status")
    if status == "need_input":
        st = raw.get("step")
        if not isinstance(st, Mapping):
            raise ValueError("setup: need_input requires step")
        sid = st.get("id")
        if not isinstance(sid, str) or not _STEP_ID.match(sid):
            raise ValueError("setup: bad step id")
        schema = st.get("schema")
        if not isinstance(schema, Mapping) or schema.get("type") != "object" \
                or not isinstance(schema.get("properties"), Mapping):
            raise ValueError("setup: step schema must be an object schema with properties")
        sensitive = st.get("sensitive", False)
        if not isinstance(sensitive, bool):
            raise ValueError("setup: sensitive must be a boolean")
        retry = raw.get("retry_after_s")
        if retry is not None and (isinstance(retry, bool) or not isinstance(retry, int)
                                  or not 0 <= retry <= MAX_RETRY_AFTER_S):
            raise ValueError("setup: bad retry_after_s")
        step = SetupStep(id=sid, title=_text(st, "title", MAX_SETUP_TITLE) or "",
                         message=_text(st, "message", MAX_SETUP_MESSAGE, required=False) or "",
                         schema=dict(schema), sensitive=sensitive)
        return SetupResult("need_input", step=step, retry_after_s=retry)
    if status == "done":
        outs = raw.get("secret_outputs", {})
        if not isinstance(outs, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in outs.items()):
            raise ValueError("setup: secret_outputs must map strings to strings")
        if any(is_reserved_tool(k) for k in outs):
            raise ValueError("setup: reserved output name")
        return SetupResult("done", secret_outputs=dict(outs),
                           account_label=_text(raw, "account_label", MAX_SETUP_TITLE,
                                               required=False))
    if status == "error":
        restart = raw.get("restart", False)
        if not isinstance(restart, bool):
            raise ValueError("setup: restart must be a boolean")
        return SetupResult("error", message=_text(raw, "message", MAX_SETUP_MESSAGE),
                           restart=restart)
    raise ValueError("setup: unknown status")


# ------------------------------------------------------------------ secret outputs

class SecretSink(Protocol):
    """Where secret outputs go (ARCH §4.5, ADR 0020 #19). M2a: server-key-encrypted file;
    M3: vaultd.

    ``write_output`` writes only into a fresh item core created for (instance, slot);
    it never touches an owner item. Undeclared slot -> ``SecretNotAllowed``. Returns the
    item ref. Implementations register ``value`` with the scrubber before storing it.
    """

    async def write_output(self, upstream_id: str, slot: str, value: str) -> str: ...
    async def unbind(self, upstream_id: str) -> int: ...  # on remove; items go to trash


# ------------------------------------------------------------------ events (ARCH §4.9)

@dataclass(frozen=True)
class EventCaps:
    """Core-side caps per instance (ADR 0020 #23); the bridge's own checks don't count."""

    rate_per_s: int = 20
    burst: int = 100
    max_rows: int = 5_000
    max_bytes: int = 20 * 1024 * 1024  # of data_json per instance
    event_max_bytes: int = 16 * 1024
    retention: timedelta = timedelta(days=7)
    degrade_after_rate_s: int = 60  # over-rate this long -> degraded
    degrade_cap_hits_per_hour: int = 2  # hitting the row/byte cap this often -> degraded


DEFAULT_EVENT_CAPS = EventCaps()


@dataclass(frozen=True)
class ConnectorEvent:
    """An event is content, never a command: it has no principal field (IMP-8)."""

    id: str  # server ULID
    upstream_id: str
    type: str  # must be declared in the approved manifest
    ts: datetime  # receive time
    data: Mapping[str, Any] = field(repr=False)
    sensitive: bool = False

    @property
    def source(self) -> str:
        return f"connector:{self.upstream_id}"


@dataclass(frozen=True)
class IngestReport:
    accepted: int = 0
    rejected: Mapping[str, int] = field(default_factory=dict)  # reason -> count
    dropped_oldest: int = 0
    degraded: bool = False


class ConnectorEvents(Protocol):
    """Connector event store + fan-out (WS-C3). ``ingest`` re-validates everything the
    bridge sent against the approved manifest and the caps; it stamps id/ts/source."""

    async def ingest(self, upstream_id: str,
                     raw: Sequence[Mapping[str, Any]]) -> IngestReport: ...
    async def recent(self, *, type: str | None = None, since: datetime | None = None,
                     limit: int = 50,
                     upstream_id: str | None = None) -> Sequence[ConnectorEvent]: ...
    def subscribe(self) -> AsyncIterator[ConnectorEvent]: ...


@dataclass(frozen=True)
class NotificationRule:
    """Owner rule bound to one instance + one type (ADR 0020 #22)."""

    id: UUID
    upstream_id: str
    event_type: str
    filter: Mapping[str, Any] = field(default_factory=dict)  # equality over data keys
    sinks: tuple[str, ...] = ("log",)
    enabled: bool = True

    def matches(self, ev: ConnectorEvent) -> bool:
        if not self.enabled or ev.upstream_id != self.upstream_id \
                or ev.type != self.event_type:
            return False
        return all(ev.data.get(k) == v for k, v in self.filter.items())


# ------------------------------------------------------------------ connect (fix F12)
ConnectKind = Literal["connected", "setup", "catalog", "review", "unsupported", "refused",
                      # ADR 0096: remove / restart / update, done at once or asked for
                      "done", "approval"]


@dataclass(frozen=True)
class ConnectOutcome:
    """What the connector service decided for one ``connect`` call.

    ``message`` is core-templated text: it never repeats the pasted input (which may hold a
    secret the model channel must not get back). ``link`` is a panel URL on this server.
    """

    kind: ConnectKind
    message: str
    link: str | None = None
    service: str | None = None  # namespace or catalog id, never raw pasted text
    detected: str | None = None  # source kind from inference (remote, npm, ...)


class ConnectService(Protocol):
    """Provided by the connector lifecycle (WS-C3) in slot ``connectors``.

    Catalog id -> deep link; instance in ``needs_config``/``auth_required`` -> setup link;
    anything else -> **offline** inference with ``channel="model"`` (zero outbound
    requests; secrets found in the text are dropped) -> a review draft link. Never installs.
    Quotas (10 drafts/h per connection) are enforced there and come back as ``refused``.
    """

    async def connect(self, text: str, *, principal: Principal, reason: str | None,
                      channel: InputChannel) -> ConnectOutcome: ...


# ------------------------------------------------------------------ cold start (fix F6)
@dataclass(frozen=True)
class ColdStartHint:
    """A manifest ``cold_start_pin`` hint of an approved instance. Tiering honours it only
    for trust ``first_party``/``curated``, at most 2 per instance (ARCH §3.5)."""

    upstream_id: str  # instance id
    tool: str  # upstream-native tool name, as in the manifest
    trust: Trust  # derived trust of the connector (never from the manifest)


class ColdStartHintSource(Protocol):
    async def cold_start_hints(self) -> Sequence[ColdStartHint]: ...

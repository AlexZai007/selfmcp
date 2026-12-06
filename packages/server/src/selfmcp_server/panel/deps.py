"""What the panel consumes. Every dependency is optional: a screen whose backend is not
wired says so instead of failing, so the panel runs against fakes, against a partly
integrated app and against the full one (PLAN M3 "Consume other WS through fakes")."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import ApprovalService
from selfmcp_core.contracts.devices import DeviceRegistry
from selfmcp_core.contracts.inbox import Inbox, TaintTracker
from selfmcp_core.contracts.panel import PanelSessions
from selfmcp_core.contracts.vault import VaultClient

if TYPE_CHECKING:
    from selfmcp_server.connectors.module import ConnectorModule
    from selfmcp_server.gateway.elicit_relay import ElicitRelay
    from selfmcp_server.panel.push import PushService


class PanelSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_PANEL_", env_file=None,
                                      extra="ignore", frozen=True)

    enabled: bool = True
    catalog_dir: Path | None = None  # curated manifests (M4); default <repo>/catalog/connectors
    push: bool = True  # Web Push sink (needs https and an installed PWA to be useful)
    # Extra push service host suffixes, comma separated (the built-in list covers the
    # browser vendors' services).
    push_hosts: str = ""
    max_paste_chars: int = 20_000


class OwnerLogin(Protocol):
    """Password + TOTP check of the owner (the fallback factor, ARCH §5.4)."""

    def throttled(self, ip: str) -> float: ...  # seconds to wait; 0 = go on
    async def verify(self, password: str, totp: str, *, ip: str) -> UUID | None: ...


@dataclass(frozen=True)
class ConnectionView:
    id: UUID
    label: str
    family: str
    mode: str
    scopes: tuple[str, ...]
    created_at: datetime
    device_id: UUID | None = None
    upstream_allow: tuple[str, ...] | None = None
    last_used_at: datetime | None = None
    last_ip: str | None = None
    revoked_at: datetime | None = None


class Connections(Protocol):
    async def list(self) -> Sequence[ConnectionView]: ...
    async def revoke(self, connection_id: UUID) -> bool: ...
    # Optional: ``async def set_scopes(connection_id, scopes) -> bool`` (preset change).


@dataclass(frozen=True)
class ActivityRow:
    ts: datetime
    tool: str
    status: str
    client_family: str
    upstream: str | None = None
    connection_id: UUID | None = None
    device_id: UUID | None = None
    duration_ms: int = 0
    error_code: str | None = None
    draft_id: str | None = None
    note_commit: str | None = None
    args_hash: str | None = None  # first hex digits of the HMAC, never the arguments
    args_size: int = 0
    result_size: int = 0


@dataclass(frozen=True)
class ActivityStats:
    since: datetime
    total: int = 0
    top_tools: Sequence[dict[str, Any]] = ()  # tool, calls, errors
    errors: Sequence[dict[str, Any]] = ()  # status, error_code, tool, n
    by_family: Sequence[dict[str, Any]] = ()  # client_family, calls, p50_ms, p95_ms


class ActivitySource(Protocol):
    async def recent(self, *, limit: int = 50, before: datetime | None = None,
                     upstreams: Sequence[str] | None = None) -> Sequence[ActivityRow]: ...
    async def stats(self, since: datetime) -> ActivityStats: ...


@dataclass(frozen=True)
class CatalogItem:
    id: str
    title: str
    description: str = ""
    # ADR 0096: where it comes from, before install (https links only)
    source: str = ""
    version: str = ""
    links: tuple[tuple[str, str], ...] = ()


class CatalogSource(Protocol):
    async def entries(self) -> Sequence[CatalogItem]: ...


@dataclass
class PanelDeps:
    public_url: str
    clock: Clock = system_clock
    settings: PanelSettings = field(default_factory=PanelSettings)
    sessions: PanelSessions | None = None
    login: OwnerLogin | None = None
    approvals: ApprovalService | None = None
    vault: VaultClient | None = None
    inbox: Inbox | None = None
    outbox: Any = None  # contracts.outbox.OutboxAdmin (optional ``reject``)
    questions: ElicitRelay | None = None  # upstream elicitations (ADR 0036)
    connectors: ConnectorModule | None = None
    devices: DeviceRegistry | None = None
    connections: Connections | None = None
    taint: TaintTracker | None = None
    activity: ActivitySource | None = None
    catalog: CatalogSource | None = None
    market: Any = None  # panel.market.Market: the Add MCP marketplace (ADR 0101)
    push: PushService | None = None
    # ``modules.vault.KeepAwake``: which connection last kept the vault awake (Home)
    vault_awake: Any = None
    # M4 (ADR 0058): catalog store (held tools, release) and the bulk effects review
    catalog_store: Any = None  # selfmcp_server.catalog.CatalogBase
    effects_review: Any = None  # selfmcp_server.catalog.effects.PgEffectsReview
    # M6 (ADR 0076): the Updates screen (``ops.update.panel.UpdatesSource``)
    updates: Any = None
    # M6 (ADR 0078/0082): the Backups screen (``ops.backup.panel.BackupsSource``)
    backups: Any = None
    # ADR 0085: how each device runs its local MCPs (``devices.local_entries``)
    local_entries: Any = None
    # M7 (ADR 0089): the Share screen (``routes.share.SpacesAdmin``) and note provenance
    # (``contracts.spaces.ProvenanceStore``), both from WS-Spaces
    spaces: Any = None
    provenance: Any = None
    # the upstream registry (``contracts.tools.UpstreamRegistry``): a catalog row's provider
    # kind, trust and egress, read the same way the guest front reads them (ADR 0089 #4)
    upstreams: Any = None
    # ADR 0095: the Security screen. ``auth.passkeys.Passkeys`` (registration, list,
    # rename, revoke) and an async callable giving the owner's sign-in authenticator
    # secret, which the owner may copy into vaultd for vault actions (``totp_set``)
    passkeys: Any = None
    owner_totp: Any = None
    # ADR 0096: the owner's permission settings (``modules.permissions.Permissions``)
    permissions: Any = None
    # ADR 0099: per-device / per-client MCP access (``modules.permissions.access``) and
    # the skills store (Skills screen)
    access: Any = None
    skills: Any = None
    # ADR 0102: Settings -> Notifications & Telegram (``modules.owner_bot.OwnerBot``)
    owner_bot: Any = None
    # ADR 0101: the owner's notes for the Home dashboard (a callable giving
    # ``modules.notes_web.owner_ops.OwnerNotes`` or None), set by the notes viewer
    notes: Any = None
    # ADR 0105: Advanced -> Usage statistics (``modules.telemetry.TelemetryAdmin``)
    telemetry: Any = None

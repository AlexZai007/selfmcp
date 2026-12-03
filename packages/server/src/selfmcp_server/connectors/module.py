"""Wiring of the connector lifecycle: one ``ConnectorModule`` per app context or CLI run."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.connectors import ConnectorManifest, SourceOrigin
from selfmcp_core.contracts.types import InputChannel, Trust
from selfmcp_server.connectors import policy
from selfmcp_server.connectors.bridge import BridgeGateway
from selfmcp_server.connectors.elicitation import RequestStateCodec, Signer
from selfmcp_server.connectors.events import EventCollector, EventsProvider, NotificationRules
from selfmcp_server.connectors.ports import (
    BridgeEvents,
    DeriveTrust,
    Infer,
    Inferred,
    Orchestrator,
    ParseManifest,
    Prober,
)
from selfmcp_server.connectors.registry import ConnectorService, output_slot_names
from selfmcp_server.connectors.registry import input_slots as _input_slots
from selfmcp_server.connectors.review import DraftStore, ReviewBackend
from selfmcp_server.connectors.secrets import FileSecretStore, InstanceScrubber
from selfmcp_server.connectors.setup import SetupDriver
from selfmcp_server.connectors.store import (
    Cipher,
    ConnectorStore,
    EventStore,
    MemoryConnectorStore,
    MemoryEventStore,
    SqlConnectorStore,
    SqlEventStore,
)

log = logging.getLogger(__name__)


class ConnectorsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_CONNECTORS_", env_file=None,
                                      extra="ignore", frozen=True)

    store: str = "auto"  # auto | memory | sql
    service_budget_mb: int = 300  # SELFMCP_CONNECTORS_SERVICE_BUDGET_MB (ARCH §4.7)
    release_digests_file: Path | None = None  # dev builds: the build's own digest list
    secrets_file: Path | None = None  # default <data>/connectors/secrets.bin
    drafts_dir: Path | None = None  # default <data>/connectors/drafts


def real_derive_trust(release_file: Path | None) -> DeriveTrust:
    """WS-C1 ``derive_trust`` with the release digest list bound."""
    from selfmcp_core.connectors.trust import EMPTY_RELEASE, ReleaseDigests, derive_trust

    release = ReleaseDigests.load(release_file) if release_file else EMPTY_RELEASE
    fn: Callable[[SourceOrigin], Trust] = functools.partial(derive_trust, release=release)
    return fn


def real_infer() -> Infer:
    from selfmcp_core.connectors.infer import infer

    def run(text: str, channel: InputChannel, /) -> list[Inferred]:
        return list(infer(text, channel).items)

    return run


def real_parse_manifest() -> ParseManifest:
    from selfmcp_core.connectors.manifest import parse_manifest

    def run(raw: Mapping[str, Any], /) -> ConnectorManifest:
        return parse_manifest(raw)

    return run


@dataclass
class ConnectorModule:
    registry: ConnectorService
    scrubber: InstanceScrubber
    secrets: FileSecretStore
    setup: SetupDriver
    events: EventCollector
    rules: NotificationRules
    bridge: BridgeGateway
    review: ReviewBackend | None
    codec: RequestStateCodec
    events_provider: EventsProvider
    base_url: str


def build_module(*, store: ConnectorStore, event_store: EventStore, cipher: Cipher,
                 signer: Signer, secrets_file: Path, base_url: str,
                 derive_trust: DeriveTrust, drafts: DraftStore | None = None,
                 infer: Infer | None = None, parse_manifest: ParseManifest | None = None,
                 orchestrator: Orchestrator | None = None, prober: Prober | None = None,
                 bridge_events: BridgeEvents | None = None, service_budget_mb: int = 300,
                 server_hosts: tuple[str, ...] = (), clock: Clock = system_clock,
                 ) -> ConnectorModule:
    scrubber = InstanceScrubber(clock)
    holder: dict[str, ConnectorService] = {}

    async def slots(upstream_id: str) -> tuple[frozenset[str], frozenset[str]]:
        try:
            mj = await holder["r"].manifest_json(upstream_id)
        except Exception:
            return frozenset(), frozenset()
        return frozenset(_input_slots(mj)), output_slot_names(mj)

    secret_store = FileSecretStore(secrets_file, cipher, slots=slots, scrubber=scrubber,
                                   clock=clock)
    registry = ConnectorService(store, derive_trust=derive_trust, orchestrator=orchestrator,
                                secret_sink=secret_store, service_budget_mb=service_budget_mb,
                                server_hosts=server_hosts)
    holder["r"] = registry
    setup = SetupDriver(registry, orchestrator, secret_store, scrubber,
                        server_hosts=server_hosts, clock=clock)
    rules = NotificationRules(store, registry, scrubber=scrubber)

    async def notify_owner(upstream_id: str, text: str) -> None:
        # M2a owner channel = the built-in log sink (messenger sinks arrive in M2b)
        sink = rules.sinks.get("log")
        if sink is not None:
            await sink.send("SelfMCP", policy.defang_urls(scrubber.scrub(upstream_id, text)))

    events = EventCollector(registry, event_store, scrubber=scrubber, clock=clock, rules=rules,
                            notify_owner=notify_owner)
    bridge = BridgeGateway(registry, events, secret_store, scrubber, bridge=bridge_events)
    review = None
    if drafts is not None and infer is not None and parse_manifest is not None:
        review = ReviewBackend(registry, drafts, infer=infer, parse_manifest=parse_manifest,
                               prober=prober, owner_items=secret_store, clock=clock)
    return ConnectorModule(registry=registry, scrubber=scrubber, secrets=secret_store,
                           setup=setup, events=events, rules=rules, bridge=bridge,
                           review=review, codec=RequestStateCodec(signer, clock),
                           events_provider=EventsProvider(events), base_url=base_url)


def sql_stores(engine: Callable[[], AsyncEngine],
               cipher: Cipher) -> tuple[ConnectorStore, EventStore]:
    return SqlConnectorStore(engine), SqlEventStore(engine, cipher)


def memory_stores() -> tuple[ConnectorStore, EventStore]:
    return MemoryConnectorStore(), MemoryEventStore()

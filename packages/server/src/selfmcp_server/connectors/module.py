"""Wiring of the connector lifecycle: one ``ConnectorModule`` per app context or CLI run."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.connectors import runconf
from selfmcp_core.contracts.connectors import ConnectorManifest, SourceOrigin
from selfmcp_core.contracts.types import InputChannel, Trust
from selfmcp_server.connectors import policy
from selfmcp_server.connectors.bridge import BridgeGateway
from selfmcp_server.connectors.elicitation import RequestStateCodec, Signer
from selfmcp_server.connectors.events import EventCollector, EventsProvider, NotificationRules
from selfmcp_server.connectors.hub import ConnectorHub
from selfmcp_server.connectors.notify import NotifyService
from selfmcp_server.connectors.notify import attach as attach_notify
from selfmcp_server.connectors.ports import (
    BridgeEvents,
    DeriveTrust,
    Infer,
    Inferred,
    Orchestrator,
    ParseManifest,
    Prober,
)
from selfmcp_server.connectors.registry import (
    ConnectorService,
    effective_config,
    output_slot_names,
)
from selfmcp_server.connectors.registry import input_slots as _input_slots
from selfmcp_server.connectors.review import DraftStore, ReviewBackend
from selfmcp_server.connectors.runner import (
    ArtifactIndex,
    BridgeAPI,
    LocalSources,
    RunnerOrchestrator,
    RunRecord,
)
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
    # Hub -> runner path (F7, ADR 0032). Without an orchestrator URL only remote connectors
    # are served; package sources stay installable in tests through fakes.
    orchestrator_url: str = ""  # e.g. http://orchestrator:8090 (core network)
    orchestrator_token: str = ""  # = SELFMCP_ORCH_TOKEN of the orchestrator
    bridge_sockets_dir: Path = Path("/run/selfmcp-bridge")  # the sockets volume, read-only
    sources_dir: Path | None = None  # local sources; default <data>/connectors/sources
    artifacts_file: Path | None = None  # default <data>/connectors/artifacts.json
    hub_interval_s: float = 3.0


def real_derive_trust(release_file: Path | None) -> DeriveTrust:
    """WS-C1 ``derive_trust`` with the release digest list bound."""
    from selfmcp_core.connectors.trust import EMPTY_RELEASE, ReleaseDigests, derive_trust

    release = ReleaseDigests.load(release_file) if release_file else EMPTY_RELEASE
    fn: Callable[[SourceOrigin], Trust] = functools.partial(derive_trust, release=release)
    return fn


def _curated_manifests(root: Path | None) -> list[Any]:
    """The shipped catalog's manifests, so a pasted ``uvx mcp-server-time`` or the bare
    catalog id ``time`` resolves to the reviewed, pinned entry (ADR 0095: the panel's
    catalog buttons paste the id, and it matched nothing)."""
    from selfmcp_server.catalog.curated import FileCuratedCatalog

    try:
        cat = FileCuratedCatalog(root)
    except Exception:  # no catalog shipped: pastes infer from scratch
        log.warning("curated catalog not loadable", exc_info=True)
        return []
    return [cat.manifest(cid) for cid in cat.ids()]


def real_infer(local_only_dir: Path | None = None, curated_root: Path | None = None) -> Infer:
    """``infer`` with the local-only catalog data (``catalog/local-only``, ADR 0085), so a
    pasted browser or desktop MCP is a device capability here too. ``placement="server"``
    is the owner's "move to the server" from the Devices screen."""
    from selfmcp_core.connectors.infer import InferCatalog, infer
    from selfmcp_core.connectors.placement import load_local_only

    cache: list[InferCatalog] = []

    def catalog() -> InferCatalog:
        if not cache:
            if local_only_dir is not None:
                folder: Path | None = local_only_dir
            else:
                from selfmcp_server.catalog.curated import default_root

                folder = default_root() / "local-only"
            manifests, signals = load_local_only(folder)
            root = curated_root if curated_root is not None else (
                folder.parent if folder is not None else None)
            cache.append(InferCatalog(curated=_curated_manifests(root),
                                      local_only=manifests, signals=signals))
        return cache[0]

    def run(text: str, channel: InputChannel, /, *,
            placement: Literal["auto", "server"] = "auto",
            keep_values: bool = False) -> list[Inferred]:
        return list(infer(text, channel, catalog=catalog(), placement=placement,
                          keep_values=keep_values).items)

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
    secrets: Any  # FileSecretStore (M2a, no vaultd) or VaultdSecretStore (ADR 0049)
    setup: SetupDriver
    events: EventCollector
    rules: NotificationRules
    bridge: BridgeGateway
    review: ReviewBackend | None
    codec: RequestStateCodec
    events_provider: EventsProvider
    base_url: str
    hub: ConnectorHub | None = None
    runner: RunnerOrchestrator | None = None
    sources: LocalSources | None = None
    parse_manifest: ParseManifest | None = None
    notify: NotifyService | None = None  # opt-in sinks (M2b, ADR 0035); set by build_module
    file_secrets: FileSecretStore | None = None  # the M2a file, kept for the migration
    # ADR 0096: the owner's permission settings (``modules.permissions.Permissions``) and
    # the approvals module's ``RequestSubject`` (set by approvals at registration)
    permissions: Any = None
    owner_requests: Any = None

    @property
    def run_settings(self) -> Any:
        """``runsettings.RunSettings`` over the registry (ADR 0100)."""
        from selfmcp_server.connectors.runsettings import RunSettings

        return RunSettings(self.registry)


def curated_lock_files(root: Path | None = None) -> Callable[[Mapping[str, Any]],
                                                              dict[str, str]]:
    """Approved manifest -> the shipped catalog's resolved lockfiles (``InstallSpec.files``)
    for a connector installed from the curated catalog; ``{}`` otherwise or while the lock
    is unresolved. The catalog is loaded on first use (ADR 0052, ADR 0057)."""
    from selfmcp_server.connectors.registry import REVIEW_KEY

    holder: dict[str, Any] = {}

    def files(manifest: Mapping[str, Any]) -> dict[str, str]:
        review = manifest.get(REVIEW_KEY) or {}
        if not isinstance(review, Mapping) or review.get("origin") != "catalog":
            return {}
        if "c" not in holder:
            from selfmcp_server.catalog.curated import FileCuratedCatalog

            try:
                holder["c"] = FileCuratedCatalog(root)
            except Exception:  # no catalog shipped: plain installs
                log.warning("curated catalog not loadable", exc_info=True)
                holder["c"] = None
        cat = holder["c"]
        cid = str(manifest.get("id") or "")
        if cat is None or cid not in cat.ids():
            return {}
        return dict(cat.install_files(cid))

    return files


def build_module(*, store: ConnectorStore, event_store: EventStore, cipher: Cipher,
                 signer: Signer, secrets_file: Path, base_url: str,
                 derive_trust: DeriveTrust, drafts: DraftStore | None = None,
                 infer: Infer | None = None, parse_manifest: ParseManifest | None = None,
                 orchestrator: Orchestrator | None = None, prober: Prober | None = None,
                 bridge_events: BridgeEvents | None = None, service_budget_mb: int = 300,
                 server_hosts: tuple[str, ...] = (), clock: Clock = system_clock,
                 runner_api: Any = None, bridge_client: BridgeAPI | None = None,
                 artifacts_file: Path | None = None, sources_dir: Path | None = None,
                 hub_interval_s: float = 3.0, vault: Any = None,
                 runtime_required: bool = False,
                 ) -> ConnectorModule:
    """``vault``: a ``contracts.vault.VaultClient``. With it connector secrets live in
    vaultd (``VaultdSecretStore``); without it in the M2a file store."""
    scrubber = InstanceScrubber(clock)
    holder: dict[str, ConnectorService] = {}

    async def slots(upstream_id: str) -> tuple[frozenset[str], frozenset[str]]:
        try:
            mj = await holder["r"].manifest_json(upstream_id)
            inst = await holder["r"].instance(upstream_id)
        except Exception:
            return frozenset(), frozenset()
        # ADR 0100: this copy's own vault env values and secret files are slots too
        own = runconf.from_config(inst.config if inst else None).slots()
        return frozenset(_input_slots(mj)) | own, output_slot_names(mj)

    file_store = FileSecretStore(secrets_file, cipher, slots=slots, scrubber=scrubber,
                                 clock=clock)
    secret_store: Any = file_store
    if vault is not None:
        from selfmcp_server.connectors.vault_store import VaultdSecretStore

        secret_store = VaultdSecretStore(vault, slots=slots, scrubber=scrubber)
    sources = LocalSources(sources_dir)
    runner: RunnerOrchestrator | None = None
    if runner_api is not None and bridge_client is not None:
        async def records(instance_id: str) -> RunRecord:
            reg = holder["r"]
            inst = await reg.instance(instance_id)
            if inst is None:
                raise KeyError(instance_id)
            conn = await reg.connector(inst.connector_id)
            if conn is None:
                raise KeyError(inst.connector_id)
            mj = conn.manifest_json
            run = runconf.from_config(inst.config)
            values: dict[str, str] = {}
            for name in [*_input_slots(mj), *sorted(run.slots()),
                         *sorted(output_slot_names(mj))]:
                try:
                    values[name] = await secret_store.resolve(instance_id, name)
                except Exception:  # noqa: S112 - unbound optional slot
                    continue
            mode = await reg.store.run_mode(instance_id) or "on_demand"
            cfg = {k: v for k, v in effective_config(mj, inst.config).items()
                   if k != runconf.RUN_KEY}
            return RunRecord(manifest=mj, config=cfg, secrets=values,
                             pin=conn.artifact_digest, run_mode=mode,  # type: ignore[arg-type]
                             run=run)

        runner = RunnerOrchestrator(runner_api, bridge_client, records=records,
                                    index=ArtifactIndex(artifacts_file or
                                                        secrets_file.with_name(
                                                            "artifacts.json")),
                                    sources=sources, scrub=scrubber.add_permanent)
        runner.lock_files = curated_lock_files()
        orchestrator = orchestrator or runner
        bridge_events = bridge_events or runner
    registry = ConnectorService(store, derive_trust=derive_trust, orchestrator=orchestrator,
                                secret_sink=secret_store, service_budget_mb=service_budget_mb,
                                server_hosts=server_hosts,
                                runtime_required=runtime_required)
    holder["r"] = registry
    setup = SetupDriver(registry, orchestrator, secret_store, scrubber,
                        server_hosts=server_hosts, clock=clock)
    rules = NotificationRules(store, registry, scrubber=scrubber)

    notify_holder: dict[str, NotifyService] = {}

    async def notify_owner(upstream_id: str, text: str) -> None:
        # The reason stays in the server log; enabled sinks only learn that the instance
        # needs attention (core-written title + setup link, ADR 0035).
        sink = rules.sinks.get("log")
        if sink is not None:
            await sink.send("SelfMCP", policy.defang_urls(scrubber.scrub(upstream_id, text)))
        svc = notify_holder.get("s")
        if svc is not None:
            await svc.connector_error(upstream_id)

    events = EventCollector(registry, event_store, scrubber=scrubber, clock=clock, rules=rules,
                            notify_owner=notify_owner)
    bridge = BridgeGateway(registry, events, secret_store, scrubber, bridge=bridge_events)
    if runner is not None:
        runner.on_secret_update = bridge.secret_update
    hub = ConnectorHub(registry, base_url=base_url, runner=runner, secrets=secret_store,
                       interval_s=hub_interval_s)
    registry._on_tools_changed = hub.connector_changed
    review = None
    if drafts is not None and infer is not None and parse_manifest is not None:
        review = ReviewBackend(registry, drafts, infer=infer, parse_manifest=parse_manifest,
                               prober=prober, owner_items=secret_store, clock=clock)
    module = ConnectorModule(registry=registry, scrubber=scrubber, secrets=secret_store,
                             setup=setup, events=events, rules=rules, bridge=bridge,
                             review=review, codec=RequestStateCodec(signer, clock),
                             events_provider=EventsProvider(events), base_url=base_url,
                             hub=hub, runner=runner, sources=sources,
                             parse_manifest=parse_manifest, file_secrets=file_store)
    module.notify = notify_holder["s"] = attach_notify(module, caller=orchestrator,
                                                       clock=clock)
    return module


def sql_stores(engine: Callable[[], AsyncEngine],
               cipher: Cipher) -> tuple[ConnectorStore, EventStore]:
    return SqlConnectorStore(engine), SqlEventStore(engine, cipher)


def memory_stores() -> tuple[ConnectorStore, EventStore]:
    return MemoryConnectorStore(), MemoryEventStore()

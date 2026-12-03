"""Gateway (WS4): upstream registry, remote MCP client, dispatcher, effects, jobs, secrets."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from selfmcp_core.contracts import SecretResolver
from selfmcp_server.gateway import elicit_relay
from selfmcp_server.gateway.dispatch import Deps, GatewayDispatcher
from selfmcp_server.gateway.jobs import JobManager
from selfmcp_server.gateway.registry import GatewayRegistry
from selfmcp_server.gateway.secrets_inject import BoundSecretResolver, dev_secret_resolver
from selfmcp_server.gateway.settings import GatewaySettings
from selfmcp_server.gateway.store import GatewayStore, MemoryGatewayStore, PgGatewayStore

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["Gateway", "GatewayDispatcher", "GatewayRegistry", "build_gateway", "register"]

log = logging.getLogger(__name__)


class Gateway:
    """The wired set: registry + jobs + dispatcher (one per process)."""

    def __init__(self, registry: GatewayRegistry, jobs: JobManager,
                 dispatcher: GatewayDispatcher) -> None:
        self.registry = registry
        self.jobs = jobs
        self.dispatcher = dispatcher


def build_gateway(ctx: AppContext, *, store: GatewayStore,
                  settings: GatewaySettings | None = None) -> Gateway:
    from selfmcp_server.calllog import args_hasher

    mine = settings or GatewaySettings()
    svc = ctx.services

    # Every secret lookup of this gateway goes through the deny-by-default binding check.
    bound = BoundSecretResolver(lambda: svc.secrets, mine.secret_bindings)

    def secrets() -> SecretResolver | None:
        return bound if svc.secrets is not None else None

    registry = GatewayRegistry(store=store, settings=mine,
                               catalog=lambda: svc.require("catalog"),
                               events=lambda: svc.events, secrets=secrets,
                               builtins=lambda: list(svc.builtin_providers),
                               connectors=lambda: [p for src in svc.provider_sources
                                                   for p in src()])
    jobs = JobManager(store, soft_deadline_s=mine.soft_deadline_s,
                      hard_timeout_s=mine.hard_timeout_s, ttl=timedelta(seconds=mine.job_ttl_s),
                      clock=ctx.clock)
    def on_draft() -> Any:
        # notify sinks live in the connectors module (ADR 0035); absent in builds without it
        try:
            from selfmcp_server.connectors import get_module

            notify = get_module(ctx).notify
        except (ImportError, KeyError):
            return None
        if notify is None:
            return None

        async def hook(draft_id: str, preview: str, instance_id: str) -> None:
            await notify.draft_created(draft_id, preview=preview, about=instance_id)

        return hook

    deps = Deps(catalog=lambda: svc.require("catalog"), calllog=lambda: svc.calllog,
                secrets=secrets, outbox=lambda: svc.outbox, on_draft=on_draft)
    dispatcher = GatewayDispatcher(deps, registry, jobs,
                                   hasher=lambda: args_hasher(ctx.settings),
                                   max_result_bytes=mine.max_result_bytes, clock=ctx.clock)
    return Gateway(registry, jobs, dispatcher)


def _mode(store: str, use_fakes: bool) -> str:
    """auto -> postgres, or defer to the fakes when SELFMCP_USE_FAKES=1."""
    if store == "auto":
        return "fakes" if use_fakes else "postgres"
    return store


def register(ctx: AppContext) -> None:
    from selfmcp_server.gateway.cli import build

    mine = GatewaySettings()
    mode = _mode(mine.store, ctx.settings.use_fakes)
    if mode == "fakes":
        return  # SELFMCP_USE_FAKES: FakeDispatcher / FakeUpstreamRegistry fill the slots
    store: GatewayStore = (MemoryGatewayStore() if mode == "memory"
                           else PgGatewayStore(lambda: ctx.engine))
    gw = build_gateway(ctx, store=store, settings=mine)
    ctx.provide("dispatcher", gw.dispatcher)
    ctx.provide("upstreams", gw.registry)
    if ctx.services.secrets is None:
        ctx.provide("secrets", dev_secret_resolver(
            mine.secrets_file or ctx.settings.secrets_dir / "dev.env"))
    ctx.add_cli(build(ctx, lambda: gw.registry), "upstream")
    elicit_relay.register(ctx)  # ``selfmcp inbox ...`` (M2b WS-Relay, ADR 0036)

    async def startup() -> None:
        try:
            await gw.registry.start()
        except Exception:
            log.exception("gateway: registry start failed; upstreams load on first use")

    async def shutdown() -> None:
        await gw.dispatcher.drain_notices()
        await gw.registry.stop()
        await gw.jobs.shutdown()

    ctx.on_startup(startup)
    ctx.on_shutdown(shutdown)

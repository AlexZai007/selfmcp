"""Gateway (WS4): upstream registry, remote MCP client, dispatcher, effects, jobs, secrets."""

from __future__ import annotations

import logging
import time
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
from selfmcp_server.gateway.taint import MemoryTaintTracker, PgTaintTracker

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["Gateway", "GatewayDispatcher", "GatewayRegistry", "build_gateway", "register"]

log = logging.getLogger(__name__)
TOUCH_EVERY_S = 60.0  # vault activity pings per process (relock is counted in hours)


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

    arg_resolver: list[Any] = []  # (vault client, resolver) once the vault module is there

    def secrets() -> SecretResolver | None:
        base = bound if svc.secrets is not None else None
        vault = getattr(ctx, "vault_module", None)
        if vault is None:
            return base
        # tool-argument refs to owner items go to vaultd, which checks the item's
        # ``bound_upstreams`` (ADR 0093); everything else keeps the binding-checked path
        if not arg_resolver or arg_resolver[0] is not vault.client:
            from selfmcp_core.vault_secrets import VaultArgResolver

            arg_resolver[:] = [vault.client, VaultArgResolver(vault.client, base)]
        return arg_resolver[1]  # type: ignore[no-any-return]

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

    # Session taint (M3): a ``taint`` slot wins when another module provides one.
    own_taint = (MemoryTaintTracker(clock=ctx.clock, ttl=timedelta(seconds=mine.taint_ttl_s))
                 if isinstance(store, MemoryGatewayStore)
                 else PgTaintTracker(lambda: ctx.engine, clock=ctx.clock,
                                     ttl=timedelta(seconds=mine.taint_ttl_s)))

    def taint() -> Any:
        if not mine.taint:
            return None
        return getattr(svc, "taint", None) or own_taint

    last_touch: list[float] = [float("-inf")]

    def activity() -> Any:
        """``VaultSecrets.touch`` of the vault module, at most every ``TOUCH_EVERY_S``:
        the relock timer counts hours, so one RPC per burst of calls is enough. Every call
        is noted per connection for Home (``KeepAwake``)."""
        module = getattr(ctx, "vault_module", None)
        if module is None:
            return None

        async def touch(principal: Any) -> None:
            awake = getattr(module, "awake", None)
            if awake is not None:
                awake.note(principal.connection_id, principal.client_label, ctx.clock.now())
            now = time.monotonic()
            if now - last_touch[0] < TOUCH_EVERY_S:
                return
            last_touch[0] = now
            try:
                await module.secrets.touch()
            except Exception:  # never fails a tool call
                log.warning("vault touch failed", exc_info=True)

        return touch

    def spaces() -> Any:
        """``SpaceService``: the slot holds it bare (fakes) or inside the spaces module."""
        mod = getattr(svc, "spaces", None)
        inner = getattr(mod, "service", None)
        return inner if inner is not None and hasattr(inner, "scope_for") else mod

    deps = Deps(catalog=lambda: svc.require("catalog"), calllog=lambda: svc.calllog,
                secrets=secrets, outbox=lambda: svc.outbox, on_draft=on_draft, taint=taint,
                activity=activity, spaces=spaces,
                link_registry=lambda: getattr(svc, "link_registry", None),
                permissions=lambda: getattr(svc, "permissions", None))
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
    if mine.taint and getattr(ctx.services, "taint", True) is None:
        # the tracker the dispatcher uses, for the panel (shows and clears a taint)
        ctx.provide("taint", gw.dispatcher.deps.taint())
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

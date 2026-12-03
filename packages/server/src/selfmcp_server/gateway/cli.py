"""``selfmcp upstream add-remote|list|sync`` (M1; the panel replaces it in M3).

From M2a ``add-remote`` is an alias for a connector install (F7, ADR 0032): it builds a
remote manifest and installs it through the connector registry, so the remote is an
instance like any other (review choices, trust, effects, header slots). Header values are
read from the M1 secret file by reference and bound to the instance's header slots.
Without the connectors module it keeps the M1 behaviour.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import typer

from selfmcp_server.gateway.registry import GatewayRegistry, RegistryError

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

T = TypeVar("T")


def _pairs(values: list[str] | None, sep: str, what: str) -> list[tuple[str, str]]:
    out = []
    for v in values or []:
        k, s, rest = v.partition(sep)
        if not s or not k.strip() or not rest.strip():
            raise typer.BadParameter(f"{what}: expected NAME{sep}VALUE, got {v!r}")
        out.append((k.strip(), rest.strip()))
    return out


async def _alias(ctx: AppContext, source: Callable[[], Any], ns: str, url: str,
                 refs: dict[str, str], effects: dict[str, list[str]],
                 slots: dict[str, list[str]], long_running: list[str]) -> str:
    from selfmcp_core.contracts.connectors import ConnectorError
    from selfmcp_server.connectors.hub import add_remote

    values: dict[str, str] = {}
    resolver = ctx.services.secrets
    for name, ref in refs.items():
        if resolver is None:
            raise typer.BadParameter("no secret store to read --header values from")
        values[name] = await resolver.resolve(ref, upstream_id=f"u_{ns}",
                                              slot=f"header:{name}")
    async with source() as mod:
        if mod.parse_manifest is None:
            raise typer.BadParameter("manifest parser unavailable")
        try:
            inst = await add_remote(mod.registry, mod.secrets, mod.parse_manifest, ns, url,
                                    values, effects=effects, secret_slots=slots,
                                    long_running=long_running)
        except (ConnectorError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
    return (f"{inst.id}: installed as connector {inst.connector_id} ({inst.state}); "
            "the server lists its tools within seconds")


def build(ctx: AppContext, registry: Callable[[], GatewayRegistry]) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Upstream MCP servers behind the gateway.")

    def run(fn: Callable[[], Awaitable[T]]) -> T:
        async def wrapped() -> T:
            try:
                return await fn()
            finally:
                if ctx._engine is not None:
                    await ctx._engine.dispose()

        return asyncio.run(wrapped())

    @app.command("add-remote")
    def add_remote(
        ns: Annotated[str, typer.Option(help="Namespace, 1-12 chars [a-z0-9]")],
        url: Annotated[str, typer.Option(help="Streamable HTTP MCP endpoint")],
        header: Annotated[list[str] | None, typer.Option(
            help="NAME=secret:REF; the value is read from the vault per request")] = None,
        read: Annotated[list[str] | None, typer.Option(help="Tool glob declared read")] = None,
        write: Annotated[list[str] | None, typer.Option(help="Tool glob declared write")] = None,
        send: Annotated[list[str] | None, typer.Option(help="Tool glob declared send")] = None,
        secret_slot: Annotated[list[str] | None, typer.Option(
            help="TOOL:/json/pointer that may carry {\"$secret\": ...}")] = None,
        long_running: Annotated[list[str] | None, typer.Option(help="Tool glob")] = None,
    ) -> None:
        """Connect a remote MCP server. Tools not declared read/write are 'send' (drafts)."""
        refs: dict[str, str] = {}
        for name, value in _pairs(header, "=", "--header"):
            if not value.startswith("secret:"):
                raise typer.BadParameter("--header values must be secret:REF (no plain secrets"
                                         " on the command line)")
            refs[name] = value.removeprefix("secret:")
        slots: dict[str, list[str]] = {}
        for tool, ptr in _pairs(secret_slot, ":", "--secret-slot"):
            if not ptr.startswith("/"):
                raise typer.BadParameter("--secret-slot pointer must start with '/'")
            slots.setdefault(tool, []).append(ptr)
        effects = {k: v for k, v in (("read", read), ("write", write), ("send", send)) if v}

        try:
            from selfmcp_server.connectors import module_source

            source = module_source(ctx)
        except (ImportError, KeyError):
            source = None
        if source is not None:
            typer.echo(run(lambda: _alias(ctx, source, ns, url, refs, effects, slots,
                                          long_running or [])))
            return

        async def go() -> str:
            reg = registry()
            uid = await reg.add_remote(ns, url, refs, effects=effects, secret_slots=slots,
                                       long_running=long_running or [], sync=False)
            try:
                diff = await reg.sync(uid)
            except Exception as exc:
                return f"{uid} saved, but listing tools failed: {exc}"
            return (f"{uid}: {len(diff.added)} added, {len(diff.changed)} changed, "
                    f"{len(diff.gone)} gone (catalog version {diff.version})")

        try:
            typer.echo(run(go))
        except RegistryError as exc:
            raise typer.BadParameter(str(exc)) from exc

    @app.command("list")
    def list_cmd() -> None:
        """List remote upstreams (header names only, never values)."""
        async def go() -> list[dict[str, object]]:
            await registry().load()
            return registry().describe()

        typer.echo(json.dumps(run(go), indent=2))

    @app.command()
    def sync(ns: Annotated[str | None, typer.Argument(help="Namespace (default: all)")] = None,
             ) -> None:
        """Re-list tools into the catalog."""
        async def go() -> dict[str, str]:
            reg = registry()
            await reg.load()
            if ns is None:
                res = await reg.sync_all()
            else:
                res = {f"u_{ns}": await reg.sync(f"u_{ns}")}
            return {k: v if isinstance(v, str) else
                    f"+{len(v.added)} ~{len(v.changed)} -{len(v.gone)}" for k, v in res.items()}

        typer.echo(json.dumps(run(go), indent=2))

    return app

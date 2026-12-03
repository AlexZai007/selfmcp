"""``selfmcp device add|list|revoke|rename|facts|helper-token`` (ARCH §5.5).

The server CLI counts as an owner authentication event (IMP-4): only someone with shell
access to the server runs it. Devices are referenced by id; names are display only.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from pathlib import Path
from typing import Annotated, TypeVar

import typer

from selfmcp_core.contracts.devices import DEVICE_FACTS_SCOPES
from selfmcp_server.auth import scopes as sc
from selfmcp_server.auth.cli import write_secret_file
from selfmcp_server.auth.crypto import new_token, parse_duration, token_hash
from selfmcp_server.auth.records import ConnectionRec, TokenRec
from selfmcp_server.auth.service import FAMILIES, MODES, AuthService
from selfmcp_server.devices.facts import CLOSED_VALUES, parse_fact_args
from selfmcp_server.devices.registry import (
    DEVICE_KINDS,
    ConnIdentity,
    DeviceError,
    DeviceRegistryExt,
)

T = TypeVar("T")
Source = Callable[[], AbstractAsyncContextManager[tuple[AuthService, DeviceRegistryExt]]]


def _run[T](source: Source,
            fn: Callable[[AuthService, DeviceRegistryExt], Awaitable[T]]) -> T:
    async def main() -> T:
        async with source() as (svc, reg):
            return await fn(svc, reg)

    return asyncio.run(main())


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise typer.BadParameter("expected a device id (uuid)") from exc


def _emit_token(token: str, token_file: Path | None) -> None:
    if token_file:
        write_secret_file(token_file, token + "\n")
        typer.echo(f"token written to {token_file}", err=True)
    else:
        typer.echo(token)


async def issue_helper_token(svc: AuthService, reg: DeviceRegistryExt, device_id: uuid.UUID,
                             *, expires: str = "365d") -> str:
    """Device helper token: scope exactly ``device:facts``, bound to one device (#30)."""
    d = await reg.get(device_id)
    if d is None or d.revoked:
        raise DeviceError("unknown or revoked device")
    ttl = parse_duration(expires)
    if ttl <= timedelta(0) or ttl > timedelta(days=svc.config.static_max_days):
        raise DeviceError(f"expiry must be positive and at most {svc.config.static_max_days}d")
    now = svc.clock.now()
    conn = ConnectionRec(id=uuid.uuid4(), label=f"device helper ({d.name})"[:80],
                         family="other", mode="compact", scopes=sorted(DEVICE_FACTS_SCOPES),
                         created_at=now, device_id=d.id)
    raw = new_token("static")
    await svc.store.create_connection(conn)
    await svc.store.insert_token(TokenRec(
        hash=token_hash(raw), kind="static", connection_id=conn.id, resource=svc.resource,
        scopes=sorted(DEVICE_FACTS_SCOPES), created_at=now, expires_at=now + ttl))
    await reg.bind_connection(conn.id, ConnIdentity(client_verified=True, device_id=d.id))
    await svc.store.log_event("device_helper_token", ok=True, detail=f"conn={conn.id}")
    return raw


def _check_token_options(svc: AuthService, label: str, preset: str, family: str, mode: str,
                         expires: str) -> None:
    """Same checks as ``AuthService.create_static_token``, before anything is written."""
    if not label.strip() or len(label.strip()) > 80:
        raise ValueError("label is required (at most 80 characters)")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    if family not in FAMILIES:
        raise ValueError(f"family must be one of {list(FAMILIES)}")
    ttl = parse_duration(expires)
    if ttl <= timedelta(0) or ttl > timedelta(days=svc.config.static_max_days):
        raise ValueError(f"expiry must be positive and at most {svc.config.static_max_days}d")
    sc.preset_scopes(preset)


def build_device_cli(source: Source) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Devices (labels for applicability; "
                      "never permission subjects).")

    @app.command("add")
    def add(
        name: Annotated[str, typer.Option(help="Display name, e.g. work-laptop")],
        kind: Annotated[str, typer.Option(help="computer | cloud_session | "
                                          "account_surface")] = "computer",
        os: Annotated[str | None, typer.Option(help="macos | windows | linux ...")] = None,
        token_file: Annotated[Path | None, typer.Option(
            help="Also issue a static token bound to this device and write it here")] = None,
        label: Annotated[str | None, typer.Option(help="Label of that token")] = None,
        scopes: Annotated[str, typer.Option(help="Token preset: full | read-only")] = "full",
        family: Annotated[str, typer.Option(help="claude-code|claude-web|codex|other")] = "other",
        mode: Annotated[str, typer.Option(help="full | compact")] = "compact",
        expires: Annotated[str, typer.Option(help="Token lifetime (max 365d)")] = "90d",
    ) -> None:
        """Register a device (owner act). Optionally issue a static token for it."""
        if kind not in DEVICE_KINDS:
            raise typer.BadParameter(f"kind must be one of {list(DEVICE_KINDS)}")
        if os is not None and os not in CLOSED_VALUES["os"]:
            raise typer.BadParameter(f"os must be one of {sorted(CLOSED_VALUES['os'])}")

        async def go(svc: AuthService, reg: DeviceRegistryExt) -> tuple[str, str | None]:
            if token_file is not None:
                # Check the token options first, so a bad option never leaves a device
                # behind without its token.
                _check_token_options(svc, label or name, scopes, family, mode, expires)
            d = await reg.add(principal_id="owner", name=name, kind=kind,  # type: ignore[arg-type]
                              os=os, approved_by="cli")
            if token_file is None:
                return str(d.id), None
            issued = await svc.create_static_token(
                label=label or d.name, mode=mode, expires=expires, family=family,
                preset=scopes, device_id=d.id)
            await reg.bind_connection(issued.connection.id,
                                      ConnIdentity(client_verified=True, device_id=d.id))
            return str(d.id), issued.token

        try:
            dev_id, token = _run(source, go)
        except (DeviceError, ValueError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        typer.echo(dev_id)
        if token is not None:
            _emit_token(token, token_file)

    @app.command("list")
    def list_(all_: Annotated[bool, typer.Option("--all", help="Include revoked")] = False,
              ) -> None:
        """List devices: id, name, kind, os, state, connections, facts."""
        async def go(svc: AuthService, reg: DeviceRegistryExt) -> list[str]:
            conns = await reg.connections()
            out = []
            for d in await reg.list("owner", include_revoked=all_):
                n = len([c for c in conns if c.device_id == d.id and not c.revoked])
                facts = ",".join(f"{f.key}={f.value}" for f in d.facts) or "-"
                out.append("\t".join([str(d.id), d.name, d.kind, d.os or "-",
                                      "revoked" if d.revoked else "active", str(n), facts]))
            return out

        for line in _run(source, go):
            typer.echo(line)

    @app.command("revoke")
    def revoke(device_id: Annotated[str, typer.Argument(help="Device id")]) -> None:
        """Revoke a device and every connection bound to it (tokens stop at once)."""
        try:
            n = _run(source, lambda svc, reg: reg.revoke(_uuid(device_id)))
        except DeviceError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        typer.echo(f"device revoked; {n} connection(s) revoked")

    @app.command("rename")
    def rename(device_id: Annotated[str, typer.Argument()],
               name: Annotated[str, typer.Argument()]) -> None:
        """Rename (display only; matching is by id)."""
        try:
            _run(source, lambda svc, reg: reg.rename(_uuid(device_id), name))
        except DeviceError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        typer.echo("renamed")

    @app.command("facts")
    def facts(device_id: Annotated[str, typer.Argument()],
              items: Annotated[list[str], typer.Argument(help="key=value, repeatable")],
              ) -> None:
        """Set facts as the owner (source=owner). Keys present replace earlier values."""
        try:
            parsed = parse_fact_args(items)
            rep = _run(source, lambda svc, reg: reg.report_facts(
                _uuid(device_id), parsed, source="owner"))
        except (DeviceError, ValueError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        typer.echo(f"accepted {len(rep.accepted)}, dropped {rep.dropped}")

    @app.command("helper-token")
    def helper_token(
        device_id: Annotated[str, typer.Argument()],
        token_file: Annotated[Path | None, typer.Option(help="Write the token here (0600)")]
        = None,
        expires: Annotated[str, typer.Option(help="Lifetime (max 365d)")] = "365d",
    ) -> None:
        """Token for the device helper: scope exactly device:facts, this device only."""
        try:
            token = _run(source, lambda svc, reg: issue_helper_token(
                svc, reg, _uuid(device_id), expires=expires))
        except (DeviceError, ValueError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        _emit_token(token, token_file)

    return app

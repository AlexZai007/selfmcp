"""``selfmcp connector export <id> --server-json`` (ARCH §4.3, ADR 0037).

Prints an MCP Registry ``server.json`` for an installed connector, so its author can publish
it. Only the approved manifest is read: instance config values and secrets are never part
of it. The document goes to stdout (or ``--out``); what the format cannot carry and any
warning go to stderr.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer

from selfmcp_core.contracts.connectors import ConnectorError, ManifestRejected
from selfmcp_server.connectors.module import ConnectorModule

Run = Callable[[Callable[[ConnectorModule], Any]], Any]


def add_export_command(app: typer.Typer, run: Run) -> None:
    @app.command("export")
    def export(
        connector: Annotated[str, typer.Argument(help="Connector id (see `connector list`)")],
        server_json: Annotated[bool, typer.Option(
            "--server-json", help="Write an MCP Registry server.json")] = False,
        namespace: Annotated[str | None, typer.Option(
            help="Registry namespace for a connector without a registry name, "
                 "e.g. io.github.<owner>")] = None,
        org: Annotated[str | None, typer.Option(
            help="GitHub org for the _meta key when the name is not under io.github")] = None,
        out: Annotated[Path | None, typer.Option(help="Write to this file, not stdout")] = None,
        strict: Annotated[bool, typer.Option(
            help="Fail if any manifest field would not survive a later import")] = False,
    ) -> None:
        """Export a connector's manifest for publishing."""
        if not server_json:
            raise typer.BadParameter("choose a format: --server-json")

        async def go(mod: ConnectorModule) -> None:
            from selfmcp_core.connectors import parse_manifest, to_server_json

            conn = await mod.registry.connector(connector)
            if conn is None:
                raise ConnectorError(f"no connector with id {connector!r}")
            # keys starting with "_" are core's own notes next to the manifest (review, hold)
            raw = {k: v for k, v in conn.manifest_json.items() if not str(k).startswith("_")}
            try:
                manifest = parse_manifest(raw)
            except ManifestRejected as exc:
                raise ConnectorError(f"the stored manifest is not valid: {exc}") from exc
            result = to_server_json(manifest, namespace=namespace, org=org)
            if result.status != "ok" or result.document is None:
                raise ConnectorError(f"cannot export ({result.status}): {result.reason}")
            for warning in result.warnings:
                typer.echo(f"warning: {warning}", err=True)
            if result.lost:
                typer.echo("not carried by server.json (an import gets defaults): "
                           + ", ".join(result.lost), err=True)
                if strict:
                    raise ConnectorError("the export is not lossless (--strict)")
            text = json.dumps(result.document, indent=2, ensure_ascii=False) + "\n"
            if out is None:
                typer.echo(text, nl=False)
            else:
                out.write_text(text, encoding="utf-8")
                typer.echo(f"wrote {out}", err=True)
        run(go)

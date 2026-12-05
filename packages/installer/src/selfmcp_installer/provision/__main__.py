"""``python -m selfmcp_installer.provision`` until M5 wires it into ``selfmcp-install``.

  run --config provision.yaml [--password-stdin] [--json]
  local-env --state-dir deploy/.local [--port 8000] [--app-image selfmcp-app:dev]
  archives --out build/fresh-install --tag realvps-amd64
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Annotated

import typer

from selfmcp_installer.provision.config import ConfigError, load_config
from selfmcp_installer.provision.local import write_local_env
from selfmcp_installer.provision.report import NeedsUser, ProvisionError
from selfmcp_installer.provision.runner import provision
from selfmcp_installer.ssh import SSHError

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="SelfMCP minimal provisioner (M1).")


@app.command()
def run(
    config: Annotated[Path, typer.Option(help="Provisioning YAML (never holds the password)")],
    password_stdin: Annotated[bool, typer.Option(help="Read the SSH password from stdin")] = False,
    reset_host_key: Annotated[bool, typer.Option(help="Forget the recorded host key")] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Print the report as JSON")] = False,
) -> None:
    """Provision a fresh Ubuntu 24.04 or 26.04 server and deploy the stack (idempotent)."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    password = sys.stdin.readline().rstrip("\r\n") if password_stdin else None
    try:
        cfg = load_config(config, password=password or None,
                          reset_host_key=reset_host_key or None)
        report = asyncio.run(provision(cfg))
    except NeedsUser as exc:
        typer.echo(f"NEEDS_USER: {exc}", err=True)
        raise typer.Exit(3) from None
    except (ConfigError, ValueError, ProvisionError, SSHError) as exc:
        typer.echo(f"FAILED: {exc}", err=True)
        raise typer.Exit(1) from None
    if json_out:
        typer.echo(report.to_json())
    else:
        typer.echo(report.summary())


@app.command("local-env")
def local_env(
    state_dir: Annotated[Path, typer.Option(help="Where local.env and app.env live")],
    port: Annotated[int, typer.Option(help="Loopback port for the app")] = 8000,
    app_image: Annotated[str, typer.Option(help="App image reference")] = "selfmcp-app:dev",
    env: Annotated[str, typer.Option(help="SELFMCP_ENV: prod or dev")] = "prod",
) -> None:
    """Write the Local mode compose env (keeps an existing Postgres password)."""
    typer.echo(write_local_env(state_dir, port=port, app_image=app_image, env=env))


@app.command("archives")
def archives(
    out: Annotated[Path, typer.Option(help="Folder for the archives and provision.yaml")],
    tag: Annotated[str, typer.Option(help="Tag of the locally built images")],
    no_connectors: Annotated[bool, typer.Option(help="Only app and vaultd")] = False,
) -> None:
    """Save locally built images as archives and write --provision-settings (ADR 0103)."""
    from selfmcp_installer.provision.archives import write_settings

    typer.echo(write_settings(out, tag, connectors=not no_connectors))


if __name__ == "__main__":
    app()

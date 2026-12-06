"""``python -m selfmcp_installer.provision`` until M5 wires it into ``selfmcp-install``.

  run --config provision.yaml [--password-stdin] [--json]
  local-env --state-dir deploy/.local [--port 8000] [--app-image selfmcp-app:dev]
  archives --out build/fresh-install --tag realvps-amd64
  release [--feed oci://...] [--channel alpha] [--format json|cloud]
"""

from __future__ import annotations

import asyncio
import json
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


# release.json key -> the env name a SelfMCP Cloud host reads (release.env, host-install.sh)
CLOUD_TENANT_ENV = {
    "app": "SELFMCP_APP_IMAGE", "vaultd": "SELFMCP_VAULTD_IMAGE",
    "postgres": "SELFMCP_POSTGRES_IMAGE", "orchestrator": "SELFMCP_ORCHESTRATOR_IMAGE",
    "runner-python": "SELFMCP_RUNNER_PYTHON_IMAGE",
    "runner-node": "SELFMCP_RUNNER_NODE_IMAGE",
    "egress-proxy": "SELFMCP_EGRESS_PROXY_IMAGE"}
CLOUD_HOST_ENV = {"cloud": "CLOUD_IMAGE", "front-caddy": "CLOUD_CADDY_IMAGE",
                  "telemetry-collector": "COLLECTOR_IMAGE"}


@app.command("release")
def release(
    feed: Annotated[str, typer.Option(help="Release feed")] = "",
    channel: Annotated[str, typer.Option(help="alpha or stable")] = "",
    key: Annotated[Path | None, typer.Option(help="Public key (default: the shipped "
                                             "release-keys/release.pub)")] = None,
    fmt: Annotated[str, typer.Option("--format", help="json, or cloud: shell lines for "
                                     "`make cloud-install CLOUD_RELEASE=1`")] = "json",
) -> None:
    """Read and verify the signed release; print its images (nothing is changed)."""
    import shlex

    from selfmcp_installer.localmode.stack import repo_bundle
    from selfmcp_installer.provision import release as rel

    ch = channel or rel.DEFAULT_CHANNEL
    if ch not in ("alpha", "stable"):
        typer.echo("FAILED: --channel is alpha or stable", err=True)
        raise typer.Exit(2)
    feed = feed or rel.DEFAULT_FEED
    key_text = key.read_text("utf-8") if key else rel.shipped_key(repo_bundle())
    if key_text is None:
        typer.echo("FAILED: no release key (release-keys/release.pub)", err=True)
        raise typer.Exit(1)
    try:
        got = asyncio.run(rel.resolve(feed, ch, key_text))  # type: ignore[arg-type]
    except rel.ReleaseUnavailable as exc:
        typer.echo(f"FAILED: {rel.unreachable_text(feed, ch, str(exc))}", err=True)  # type: ignore[arg-type]
        raise typer.Exit(1) from None
    except rel.ReleaseRejected as exc:
        typer.echo(f"FAILED: {rel.rejected_text(feed, str(exc))}", err=True)
        raise typer.Exit(1) from None
    images = dict(got.release.images)
    if fmt == "cloud":
        missing = sorted((set(CLOUD_TENANT_ENV) | set(CLOUD_HOST_ENV)) - set(images))
        if missing:
            typer.echo(f"FAILED: release {got.label} has no {', '.join(missing)} image",
                       err=True)
            raise typer.Exit(1)
        pairs = " ".join(f"{v}={images[k]}" for k, v in CLOUD_TENANT_ENV.items())
        typer.echo(f"# release {got.label}, signature verified")
        typer.echo(f"RELEASE_IMAGES={shlex.quote(pairs)}")
        for k, v in CLOUD_HOST_ENV.items():
            typer.echo(f"{v}={shlex.quote(images[k])}")
        return
    typer.echo(json.dumps({"version": got.release.version, "seq": got.release.seq,
                           "channel": got.channel, "feed": feed,
                           "expires_at": got.release.expires_at.isoformat(),
                           "images": images}, indent=1, sort_keys=True))


if __name__ == "__main__":
    app()

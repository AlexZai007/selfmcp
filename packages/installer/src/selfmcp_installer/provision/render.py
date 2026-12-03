"""Render the files that land in the deploy directory. Pure functions, deterministic
output (byte-identical on re-runs, which is what makes provisioning idempotent)."""

from __future__ import annotations

import re
import secrets
from string import Template

from selfmcp_installer.provision.config import ProvisionConfig

CADDY_ACME_ROOT = "/etc/selfmcp-caddy/acme-root.pem"
# Keys generated once on the server and preserved on every later run.
PRESERVED_KEYS = ("POSTGRES_PASSWORD",)
CONNECTOR_KEYS = ("SELFMCP_ORCH_TOKEN",)  # generated once when connectors are on


class TemplateError(ValueError):
    pass


def render_caddyfile(template: str, cfg: ProvisionConfig) -> str:
    acme: list[str] = []
    if cfg.acme_ca:
        acme.append(f"acme_ca {cfg.acme_ca}")
    if cfg.acme_root:
        acme.append(f"acme_ca_root {CADDY_ACME_ROOT}")
    if cfg.acme_email:
        acme.append(f"email {cfg.acme_email}")
    values = {
        "site_address": cfg.site_address,
        "acme_global": "\n\t".join(acme) if acme else "# default ACME CA",
    }
    try:
        out = Template(template).substitute(values)
    except (KeyError, ValueError) as exc:
        raise TemplateError(f"Caddyfile.tmpl: {exc}") from exc
    return out


def parse_env(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def new_secret() -> str:
    # hex: safe inside a postgres:// URL and in compose interpolation
    return secrets.token_hex(24)


def render_compose_env(cfg: ProvisionConfig, existing: dict[str, str]) -> str:
    """Compose ``.env`` (interpolation values). Secrets already on the server are kept."""
    values: dict[str, str] = {}
    for key in PRESERVED_KEYS:
        current = existing.get(key, "")
        values[key] = current if re.fullmatch(r"[0-9a-f]{32,}", current) else new_secret()
    if cfg.connectors:
        for key in CONNECTOR_KEYS:
            current = existing.get(key, "")
            values[key] = current if re.fullmatch(r"[0-9a-f]{32,}", current) else new_secret()
    values.update({
        "COMPOSE_PROFILES": "cloud,connectors" if cfg.connectors else "cloud",
        "SELFMCP_ENV": cfg.env,
        "SELFMCP_MODE": "cloud",
        "SELFMCP_PUBLIC_URL": cfg.public_url,
        "SELFMCP_APP_IMAGE": cfg.images["app"].ref,
        "SELFMCP_POSTGRES_IMAGE": cfg.images["postgres"].ref,
        "SELFMCP_CADDY_IMAGE": cfg.images["caddy"].ref,
        "SELFMCP_APP_ENV_FILE": "./app.env",
    })
    if cfg.connectors:
        values.update({
            "SELFMCP_CONNECTORS_ORCHESTRATOR_URL": "http://orchestrator:8090",
            "SELFMCP_ORCH_FIREWALL": "host",
            "SELFMCP_RUNNER_PYTHON_IMAGE": cfg.images["runner_python"].ref,
            "SELFMCP_EGRESS_PROXY_IMAGE": cfg.images["egress_proxy"].ref,
        })
        if "runner_node" in cfg.images:
            values["SELFMCP_RUNNER_NODE_IMAGE"] = cfg.images["runner_node"].ref
    if "compose.yaml" in cfg.overlay:
        # Setting COMPOSE_FILE turns off the implicit override file, so list it too.
        files = ["compose.yaml"]
        if cfg.extra_hosts:
            files.append("compose.override.yaml")
        files.append("overlay/compose.yaml")
        values["COMPOSE_FILE"] = ":".join(files)
    lines = ["# Written by selfmcp-install (provision). Secrets are generated once and kept."]
    lines += [f"{k}={v}" for k, v in values.items()]
    return "\n".join(lines) + "\n"


def render_app_env(cfg: ProvisionConfig) -> str:
    lines = ["# Extra SELFMCP_* settings for app and worker (written by selfmcp-install)."]
    lines += [f"{k}={cfg.app_env[k]}" for k in sorted(cfg.app_env)]
    return "\n".join(lines) + "\n"


def render_compose_override(cfg: ProvisionConfig) -> str | None:
    """``compose.override.yaml`` for static host entries (e.g. a private ACME CA)."""
    if not cfg.extra_hosts:
        return None
    entries = "".join(f'      - "{name}:{ip}"\n' for name, ip in sorted(cfg.extra_hosts.items()))
    return ("# Written by selfmcp-install: host entries the containers cannot resolve.\n"
            "services:\n  caddy:\n    extra_hosts:\n" + entries)


_COMPOSE_CHANGE = re.compile(r"\b(Creat(?:ed|ing)|Recreat(?:ed|e)|Start(?:ed|ing)|Pull(?:ed|ing)"
                             r"|Remov(?:ed|ing)|Load(?:ed|ing))\b")


def compose_up_changed(output: str) -> bool:
    """Did ``docker compose up -d`` change anything? (``Running`` lines mean no.)"""
    return bool(_COMPOSE_CHANGE.search(output))

"""Render the files that land in the deploy directory. Pure functions, deterministic
output (byte-identical on re-runs, which is what makes provisioning idempotent)."""

from __future__ import annotations

import re
import secrets
from string import Template

from selfmcp_installer.provision.config import ProvisionConfig

CADDY_ACME_ROOT = "/etc/selfmcp-caddy/acme-root.pem"
# Keys generated once on the server and preserved on every later run.
# SELFMCP_APP_DB_PASSWORD: the app's own non-superuser database role (ADR 0070).
PRESERVED_KEYS = ("POSTGRES_PASSWORD", "SELFMCP_APP_DB_PASSWORD")
VAULT_KEYS = ("SELFMCP_VAULTD_DB_PASSWORD",)  # vaultd's own database role (ADR 0064)
VAULT_ROLE = "selfmcp_vault"
CONNECTOR_KEYS = ("SELFMCP_ORCH_TOKEN",)  # generated once when connectors are on


class TemplateError(ValueError):
    pass


def render_caddyfile(template: str, cfg: ProvisionConfig, *, site_address: str | None = None,
                     acme_global: str | None = None, site_tls: str | None = None) -> str:
    """Fixed mode: ``cfg.site_address`` and the global ACME CA. Chain mode passes the
    candidate's address and its issuer block (``tls.issuer_global``)."""
    if acme_global is None:
        acme: list[str] = []
        if cfg.acme_ca:
            acme.append(f"acme_ca {cfg.acme_ca}")
        if cfg.acme_root:
            acme.append(f"acme_ca_root {CADDY_ACME_ROOT}")
        if cfg.acme_email:
            acme.append(f"email {cfg.acme_email}")
        acme_global = "\n\t".join(acme) if acme else "# default ACME CA"
    values = {
        "site_address": site_address or cfg.site_address,
        "acme_global": acme_global,
    }
    try:
        out = Template(template).substitute(values)
    except (KeyError, ValueError) as exc:
        raise TemplateError(f"Caddyfile.tmpl: {exc}") from exc
    if site_tls:
        head = f"{values['site_address']} {{\n"
        if out.count(head) != 1:
            raise TemplateError("Caddyfile.tmpl: no single site block to add tls to")
        block = "".join(f"\t{line}\n" for line in site_tls.splitlines())
        out = out.replace(head, head + block + "\n", 1)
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


def _kept(existing: dict[str, str], key: str) -> str:
    current = existing.get(key, "")
    return current if re.fullmatch(r"[0-9a-f]{32,}", current) else new_secret()


def vault_role_url(password: str) -> str:
    return f"postgresql://{VAULT_ROLE}:{password}@postgres:5432/selfmcp"


def render_compose_env(cfg: ProvisionConfig, existing: dict[str, str], *,
                       public_url: str | None = None, vault_role: bool | None = None) -> str:
    """Compose ``.env`` (interpolation values). Secrets already on the server are kept.

    ``vault_role``: vaultd connects with its own role (created by the ``vault_db_role``
    step once the app has migrated the vault tables). Default: keep what ``existing``
    says, so a re-run does not switch vaultd back to the shared role."""
    values: dict[str, str] = {}
    for key in PRESERVED_KEYS:
        values[key] = _kept(existing, key)
    if cfg.connectors:
        for key in CONNECTOR_KEYS:
            values[key] = _kept(existing, key)
    if cfg.vault:
        for key in VAULT_KEYS:
            values[key] = _kept(existing, key)
    values.update({
        "COMPOSE_PROFILES": "cloud,connectors" if cfg.connectors else "cloud",
        "SELFMCP_ENV": cfg.env,
        "SELFMCP_MODE": "cloud",
        "SELFMCP_PUBLIC_URL": public_url or cfg.public_url,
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
        if "orchestrator" in cfg.images:  # a release pins it (the app image's digest)
            values["SELFMCP_ORCHESTRATOR_IMAGE"] = cfg.images["orchestrator"].ref
    for name, mb in sorted(cfg.mem_limits.items()):  # ADR 0095: a bigger host
        values[f"SELFMCP_{name.upper()}_MEM_LIMIT"] = f"{mb}m"
    if "backup" in cfg.images:
        values["SELFMCP_BACKUP_IMAGE"] = cfg.images["backup"].ref
    updater = "updater" in cfg.images
    if updater:  # ADR 0076/0082: overlay, pinned image, feed, token generated once
        values["SELFMCP_UPDATER_TOKEN"] = _kept(existing, "SELFMCP_UPDATER_TOKEN")
        values["SELFMCP_UPDATER_IMAGE"] = cfg.images["updater"].ref
        values["SELFMCP_UPDATER_FEED"] = cfg.updater_feed
        values["SELFMCP_STACK_DIR"] = cfg.deploy_dir
    if cfg.vault:
        values["SELFMCP_VAULTD_IMAGE"] = cfg.images["vaultd"].ref
        if vault_role is None:
            vault_role = "SELFMCP_VAULTD_DATABASE_URL" in existing
        if vault_role:
            values["SELFMCP_VAULTD_DATABASE_URL"] = vault_role_url(
                values["SELFMCP_VAULTD_DB_PASSWORD"])
    if "compose.yaml" in cfg.overlay or cfg.vault or updater:
        # Setting COMPOSE_FILE turns off the implicit override file, so list it too.
        files = ["compose.yaml"]
        if cfg.vault:
            files += ["compose.vaultd.yaml", "compose.peers.yaml"]
        if updater:
            files.append("compose.updater.yaml")
        if cfg.extra_hosts:
            files.append("compose.override.yaml")
        if "compose.yaml" in cfg.overlay:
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


# One-shot services that run again on every ``up`` by design (ADR 0070).
ONE_SHOT = ("migrate", "local-bootstrap")


def compose_up_changed(output: str) -> bool:
    """Did ``docker compose up -d`` change anything? (``Running`` lines mean no; a one-shot
    service starting again is not a change unless its container was (re)created.)"""
    for line in output.splitlines():
        m = _COMPOSE_CHANGE.search(line)
        if not m:
            continue
        if m.group(1).startswith("Start") and any(
                re.search(rf"[-_]{name}[-_]\d+\b", line) for name in ONE_SHOT):
            continue
        return True
    return False

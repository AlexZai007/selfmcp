"""Tenant names (the subdomain) and the host names the front serves (ADR 0104)."""

from __future__ import annotations

import re
from collections.abc import Iterable

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,22}[a-z0-9]$")
# Names a tester cannot take: the cloud's own hosts, common service names, the stack's
# own resource words (container and network names are built from them) and confusables.
RESERVED = frozenset({
    "admin", "administrator", "api", "app", "apps", "assets", "auth", "billing", "blog",
    "cdn", "cloud", "console", "dashboard", "dev", "docs", "download", "downloads", "email",
    "ftp", "git", "help", "home", "hub", "id", "imap", "invite", "join", "landing", "login",
    "mail", "mcp", "metrics", "my", "new", "news", "oauth", "ops", "owner", "panel", "pay",
    "payment", "pop", "pop3", "portal", "root", "security", "selfmcp", "setup", "signin",
    "signup", "smtp", "stage", "staging", "static", "stats", "status", "store", "support",
    "system", "telemetry", "test", "admin-console", "vpn", "web", "webmail", "welcome",
    "www", "www1", "www2", "run", "helper", "bridge", "egress", "egress-proxy", "conn",
    "art", "install", "sbx", "bout", "build", "rn", "smt", "null", "postgres", "vaultd",
    "worker", "orchestrator", "caddy", "front", "provisioner", "trash", "backup", "update",
    "updater",
})


class NameRefused(ValueError):
    """The wording is shown to the tester as is."""


def check_name(raw: str, taken: Iterable[str] = ()) -> str:
    name = raw.strip().lower()
    if not 3 <= len(name) <= 24:
        raise NameRefused("Use 3 to 24 characters.")
    if not NAME_RE.match(name):
        raise NameRefused("Use lowercase letters, digits and dashes; start with a letter "
                          "and end with a letter or digit.")
    if "--" in name:
        raise NameRefused("Two dashes in a row are not allowed.")
    if name in RESERVED:
        raise NameRefused(f"“{name}” is reserved. Pick another name.")
    if name in set(taken):
        raise NameRefused(f"“{name}” is taken. Pick another name.")
    return name


def project_of(name: str) -> str:
    """Compose project and orchestrator prefix of a tenant: ``smt-<name>``."""
    return f"smt-{name}"


def tenant_hosts(name: str, domains: Iterable[str]) -> list[str]:
    return [f"{name}.{d}" for d in domains]


def site_hosts(domains: Iterable[str]) -> list[str]:
    """Landing / sign-up hosts: the bare domain, www and cloud."""
    out: list[str] = []
    for d in domains:
        out += [d, f"www.{d}", f"cloud.{d}"]
    return out


def admin_hosts(domains: Iterable[str]) -> list[str]:
    return [f"admin.{d}" for d in domains]

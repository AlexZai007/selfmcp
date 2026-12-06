"""Cloud settings, all from ``SELFMCP_CLOUD_*`` environment variables (ADR 0104).

Nothing here names a real host: the server's ``/opt/selfmcp-cloud/cloud.env`` holds the
domains and the public address.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Literal

TlsMode = Literal["acme", "internal"]
_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
DOMAIN_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")


def _csv(v: str) -> tuple[str, ...]:
    return tuple(x.strip().lower() for x in v.split(",") if x.strip())


@dataclass(frozen=True)
class TenantDefaults:
    """Lean per-tenant limits: two testers and the owner fit a 4 GB host (ADR 0104)."""

    app_mb: int = 400
    worker_mb: int = 256
    orchestrator_mb: int = 192
    postgres_mb: int = 192
    vaultd_mb: int = 320           # Argon2id needs 256 MiB once per unlock
    cpus: float = 1.0              # per container
    service_budget_mb: int = 128   # always-on runners; the rest start on demand, idle-stop
    disk_mb: int = 2048
    max_mcps: int = 10


@dataclass(frozen=True)
class CloudConfig:
    # first domain that resolves to this host is used for new tenants; every domain
    # serves every tenant as <name>.<domain>
    domains: tuple[str, ...] = ()
    public_ip: str = ""
    probe_ip: str = ""                          # where the provisioner's HTTPS check goes
    root: str = "/opt/selfmcp-cloud"            # host path, same inside the provisioner
    state_dir: str = "/var/lib/selfmcp-cloud"   # web: SQLite
    provisioner_url: str = "http://provisioner:8701"
    provisioner_token: str = ""
    web_listen: str = "0.0.0.0:8700"
    web_port: int = 8700                        # published on 127.0.0.1 for the front
    tls: TlsMode = "acme"
    acme_email: str = ""
    acme_ca: str = ""
    telemetry_upstream: str = ""                # host:port of the statistics collector
    stats_url: str = ""                         # the collector's dashboard (console link)
    fw_dir: str = "/run/selfmcp-fw"
    first_port: int = 8101
    tenant_reserve_mb: int = 900                # refuse a new tenant below this headroom
    max_tenants: int = 20
    secure_cookies: bool = True
    rate_limit: bool = True                     # needs the front image with caddy-ratelimit
    defaults: TenantDefaults = field(default_factory=TenantDefaults)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> CloudConfig:
        e = dict(os.environ if env is None else env)

        def g(name: str, default: str = "") -> str:
            return e.get(f"SELFMCP_CLOUD_{name}", default).strip()

        domains = _csv(g("DOMAINS"))
        for dom in domains:
            if not DOMAIN_RE.match(dom):
                raise ValueError(f"SELFMCP_CLOUD_DOMAINS: not a domain: {dom!r}")
        tls = g("TLS", "acme")
        if tls not in ("acme", "internal"):
            raise ValueError("SELFMCP_CLOUD_TLS must be acme or internal")
        d = TenantDefaults()
        defaults = TenantDefaults(
            app_mb=int(g("TENANT_APP_MB", str(d.app_mb))),
            worker_mb=int(g("TENANT_WORKER_MB", str(d.worker_mb))),
            orchestrator_mb=int(g("TENANT_ORCHESTRATOR_MB", str(d.orchestrator_mb))),
            postgres_mb=int(g("TENANT_POSTGRES_MB", str(d.postgres_mb))),
            cpus=float(g("TENANT_CPUS", str(d.cpus))),
            service_budget_mb=int(g("TENANT_SERVICE_BUDGET_MB", str(d.service_budget_mb))),
            disk_mb=int(g("TENANT_DISK_MB", str(d.disk_mb))),
            max_mcps=int(g("TENANT_MAX_MCPS", str(d.max_mcps))),
        )
        return cls(
            domains=domains, public_ip=g("PUBLIC_IP"), probe_ip=g("PROBE_IP"),
            root=g("ROOT", cls.root),
            state_dir=g("STATE_DIR", cls.state_dir),
            provisioner_url=g("PROVISIONER_URL", cls.provisioner_url),
            provisioner_token=g("PROVISIONER_TOKEN"),
            web_listen=g("WEB_LISTEN", cls.web_listen), web_port=int(g("WEB_PORT", "8700")),
            tls=tls,  # type: ignore[arg-type]
            acme_email=g("ACME_EMAIL"), acme_ca=g("ACME_CA"),
            telemetry_upstream=g("TELEMETRY_UPSTREAM"), stats_url=g("STATS_URL"),
            fw_dir=g("FW_DIR", cls.fw_dir), first_port=int(g("FIRST_PORT", "8101")),
            tenant_reserve_mb=int(g("TENANT_RESERVE_MB", "900")),
            max_tenants=int(g("MAX_TENANTS", "20")),
            secure_cookies=g("SECURE_COOKIES", "1") != "0",
            rate_limit=g("RATE_LIMIT", "1") != "0",
            defaults=defaults,
        )

"""The host's front proxy: one Caddy on 80/443 (host network) that routes by host name to
each tenant's app (``127.0.0.1:<port>``, published on loopback only) and to the control
plane. Certificates are issued on demand; Caddy asks the control plane first, which only
approves the names below, so nobody can make the host request certificates for other
names (ADR 0104)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

HOST_RE = re.compile(r"^(?!-)[a-z0-9.-]{1,253}(?<!-)$")
WELCOME_DIR = "/etc/selfmcp-front/welcome"

# Request logs never carry query strings, share-link / public-note tokens or credentials
# (same rules as deploy/Caddyfile.tmpl).
_LOG_FILTER = """\
		format filter {
			wrap json
			fields {
				request>uri regexp "(/[sp]/)[^/?#]+|\\?.*" "${1}?"
				request>headers>Authorization delete
				request>headers>Cookie delete
				request>headers>Mcp-Session-Id delete
				resp_headers>Set-Cookie delete
				resp_headers>Mcp-Session-Id delete
			}
		}"""


@dataclass(frozen=True)
class TenantRoute:
    name: str
    port: int
    primary_host: str
    hosts: tuple[str, ...]
    suspended: bool = False


@dataclass(frozen=True)
class FrontConfig:
    site_hosts: tuple[str, ...]
    admin_hosts: tuple[str, ...]
    tenants: tuple[TenantRoute, ...] = ()
    web_port: int = 8700
    telemetry_upstream: str = ""
    tls: str = "acme"
    acme_email: str = ""
    acme_ca: str = ""
    rate_limit: bool = True
    # per client address and tenant: requests per minute (MCP streams count once)
    tenant_rpm: int = 600
    site_rpm: int = 120
    extra: dict[str, str] = field(default_factory=dict)

    def all_hosts(self) -> set[str]:
        out = set(self.site_hosts) | set(self.admin_hosts)
        for t in self.tenants:
            out |= set(t.hosts)
        return out


def _hosts(hosts: Iterable[str]) -> str:
    hs = sorted(set(hosts))
    for h in hs:
        if not HOST_RE.match(h) or ".." in h:
            raise ValueError(f"not a host name: {h!r}")
    return ", ".join(hs)


def _limit(zone: str, rpm: int, enabled: bool) -> str:
    if not enabled:
        return ""
    return (f"\trate_limit {{\n\t\tzone {zone} {{\n\t\t\tkey {{remote_host}}\n"
            f"\t\t\tevents {rpm}\n\t\t\twindow 1m\n\t\t}}\n\t}}\n")


def render(cfg: FrontConfig) -> str:
    g = ["{", "\tadmin localhost:2019"]
    if cfg.rate_limit:
        g.append("\torder rate_limit before basic_auth")
    if cfg.tls == "internal":
        g.append("\tlocal_certs")
    if cfg.acme_email:
        g.append(f"\temail {cfg.acme_email}")
    if cfg.acme_ca:
        g.append(f"\tacme_ca {cfg.acme_ca}")
    g += ["\ton_demand_tls {", f"\t\task http://127.0.0.1:{cfg.web_port}/internal/tls-ask",
          "\t}", "\tservers {", "\t\tprotocols h1 h2", "\t}",
          "\tlog default {", "\t\toutput stdout", _LOG_FILTER, "\t}", "}", ""]
    out = "\n".join(g) + "\n"
    tls = "\ttls {\n\t\ton_demand\n\t}\n"
    if cfg.tls == "internal":
        tls = "\ttls internal {\n\t\ton_demand\n\t}\n"
    log = "\tlog {\n\t\toutput stdout\n" + _LOG_FILTER + "\n\t}\n"
    web = f"127.0.0.1:{cfg.web_port}"

    # control plane: landing + sign-up, statistics collector under /v1/*
    if cfg.site_hosts:
        out += f"{_hosts(cfg.site_hosts)} {{\n{tls}{log}"
        out += "\theader Strict-Transport-Security \"max-age=31536000\"\n"
        out += "\t@internal path /internal/*\n\trespond @internal 404\n"
        if cfg.telemetry_upstream:
            # statistics collector (ADR 0105): public, never in the access log; the client
            # address reaches it only in X-Forwarded-For, for its in-memory rate limit
            out += ("\t@stats path /v1/stats /v1/heartbeat\n\tlog_skip @stats\n"
                    f"\treverse_proxy @stats {cfg.telemetry_upstream}\n")
        out += _limit("site", cfg.site_rpm, cfg.rate_limit)
        out += f"\treverse_proxy {web}\n}}\n\n"
    if cfg.admin_hosts:
        out += f"{_hosts(cfg.admin_hosts)} {{\n{tls}{log}"
        out += "\theader Strict-Transport-Security \"max-age=31536000\"\n"
        out += "\t@internal path /internal/*\n\trespond @internal 404\n"
        out += _limit("admin", cfg.site_rpm, cfg.rate_limit)
        if cfg.telemetry_upstream:
            # the collector's dashboard, only after the console's own sign-in; the secret
            # header comes from the front container's environment, not from this file
            out += ("\t@dash path /stats /stats/*\n\thandle @dash {\n\t\tlog_skip\n"
                    f"\t\tforward_auth {web} {{\n\t\t\turi /internal/admin-check\n\t\t}}\n"
                    f"\t\treverse_proxy {cfg.telemetry_upstream} {{\n"
                    "\t\t\theader_up x-selfmcp-dashboard-auth "
                    "{env.SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET}\n\t\t}\n\t}\n")
        out += f"\treverse_proxy {web}\n}}\n\n"

    for t in sorted(cfg.tenants, key=lambda t: t.name):
        out += f"# tenant {t.name}\n{_hosts(t.hosts)} {{\n{tls}{log}"
        if t.suspended:
            out += ("\trespond \"This SelfMCP is paused by the host. Ask the person who "
                    "invited you.\" 503\n}\n\n")
            continue
        app = f"127.0.0.1:{t.port}"
        out += "\t@usage path /_cloud/usage /_cloud/usage/*\n\trespond @usage 404\n"
        out += _limit(f"t_{t.name.replace('-', '_')}", cfg.tenant_rpm, cfg.rate_limit)
        out += ("\thandle_path /_cloud/welcome* {\n"
                f"\t\troot * {WELCOME_DIR}\n"
                "\t\theader Cache-Control no-store\n"
                "\t\theader Content-Security-Policy \"default-src 'self'; img-src 'self' "
                "data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'\"\n"
                "\t\ttry_files {path} /index.html\n"
                "\t\tfile_server\n\t}\n")
        out += "\t@setup_api path /setup/api/*\n\trequest_body @setup_api {\n"
        out += "\t\tmax_size 80MB\n\t}\n"
        out += ("\t@stream path /mcp /mcp/* /s/*\n"
                f"\treverse_proxy @stream {app} {{\n"
                f"\t\theader_up Host {t.primary_host}\n"
                "\t\tflush_interval -1\n\t\tstream_close_delay 5m\n\t}\n")
        out += (f"\treverse_proxy {app} {{\n\t\theader_up Host {t.primary_host}\n\t}}\n"
                "}\n\n")
    return out


def allowed(cfg: FrontConfig, host: str) -> bool:
    """The on-demand TLS ``ask``: only names this host serves."""
    return host.strip().lower().rstrip(".") in cfg.all_hosts()

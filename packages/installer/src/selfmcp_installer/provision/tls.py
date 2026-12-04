"""Hostname/TLS chain (ARCHITECTURE §13.4, O12, F13, F14; ADR 0064).

Candidates, in order: the owner's own domain (only when its A/AAAA record already points
at the server) -> ``<ip-dashed>.sslip.io`` -> a certificate for the IP itself
(``https://<ip>``, Let's Encrypt ``shortlived`` profile). Each candidate is issued by the
staging CA first and by the production CA only after staging worked, so a broken setup
never burns production rate limits. A rate limit or a DNS/identifier refusal moves on to
the next candidate; anything else stops with the CA's reason.

The choice lives on the server in ``<deploy_dir>/hostname.json`` (no secrets): which
names hold a production certificate and which hit a rate limit, so a re-run verifies
instead of issuing again, and a rate-limited name is not retried for a week.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Any, Literal
from urllib.parse import urlsplit

from selfmcp_installer.provision.config import LE_PRODUCTION, ProvisionConfig, is_hostname
from selfmcp_installer.provision.report import ProvisionError

CandidateKind = Literal["domain", "sslip", "ip"]
Stage = Literal["staging", "production"]
HOSTNAME_FILE = "hostname.json"
CADDY_DIR = "/etc/selfmcp-caddy"  # ./caddy on the host, mounted read-only into Caddy
STAGING_ROOT = "acme-staging-root.pem"
PRODUCTION_ROOT = "acme-root.pem"
VERIFY_ROOT = "verify-root.pem"
IP_PROFILE = "shortlived"  # Let's Encrypt issues IP certificates only in this profile
RATE_LIMIT_PAUSE = timedelta(days=7)

# Laptop-side name resolution: name -> addresses (empty when it does not resolve).
Resolver = Callable[[str], Awaitable[set[str]]]


@dataclass(frozen=True)
class Candidate:
    kind: CandidateKind
    name: str  # hostname, or the IP in its compressed text form

    @property
    def host(self) -> str:
        """The URL host part (IPv6 in brackets)."""
        return f"[{self.name}]" if ":" in self.name else self.name

    @property
    def url(self) -> str:
        return f"https://{self.host}"

    @property
    def caddy_address(self) -> str:
        """Site address for the Caddyfile. An IP needs the scheme, else Caddy would serve
        it over HTTP only."""
        return self.url if self.kind == "ip" else self.name


@dataclass(frozen=True)
class Issuer:
    stage: Stage
    ca: str
    root: str | None = None  # file name in ./caddy (trusted root of the CA's TLS endpoint)
    profile: str | None = None


@dataclass
class HostnameRecord:
    """Contents of ``hostname.json``."""

    kind: CandidateKind | None = None
    name: str | None = None
    url: str | None = None
    issued: dict[str, str] = field(default_factory=dict)        # name -> production CA
    rate_limited: dict[str, str] = field(default_factory=dict)  # name -> ISO time
    notes: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, raw: bytes | None) -> HostnameRecord:
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except ValueError:
            return cls()
        if not isinstance(data, dict):
            return cls()
        return cls(kind=data.get("kind"), name=data.get("name"), url=data.get("url"),
                   issued=dict(data.get("issued") or {}),
                   rate_limited=dict(data.get("rate_limited") or {}),
                   notes=list(data.get("notes") or [])[-10:])

    def dump(self) -> bytes:
        data = {"kind": self.kind, "name": self.name, "url": self.url,
                "issued": dict(sorted(self.issued.items())),
                "rate_limited": dict(sorted(self.rate_limited.items())),
                "notes": self.notes[-10:]}
        return (json.dumps(data, indent=2) + "\n").encode()

    def paused(self, name: str, now: datetime) -> bool:
        when = self.rate_limited.get(name)
        if not when:
            return False
        try:
            return now - datetime.fromisoformat(when) < RATE_LIMIT_PAUSE
        except ValueError:
            return False


# --------------------------------------------------------------------------- names
def sslip_name(ip: IPv4Address | IPv6Address) -> str | None:
    """``203-0-113-10.sslip.io`` / ``2001-db8--1.sslip.io``; None when the dashed form is
    not a valid host label (an IPv6 address that starts or ends with ``::``)."""
    label = str(ip).replace(".", "-").replace(":", "-")
    name = f"{label}.sslip.io"
    return name if is_hostname(name) else None


async def system_resolver(name: str) -> set[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(name, None, type=socket.SOCK_STREAM), timeout=10)
    except (OSError, TimeoutError, UnicodeError):
        return set()
    return {str(ip_address(str(info[4][0]).split("%")[0])) for info in infos}


def second_opinion(local: Resolver, server: Resolver, notes: list[str]) -> Resolver:
    """This computer's answer plus the server's (ADR 0086). A laptop behind a VPN or DNS
    filter can get a fake address (e.g. 198.18.0.0/15 "fake-ip" proxies) for a name the
    rest of the internet resolves correctly; the server sits on its provider's resolver,
    which is what the CA sees too. Staging first still proves the name before production."""

    async def resolve(name: str) -> set[str]:
        mine, theirs = await local(name), await server(name)
        if theirs and not theirs <= mine:
            notes.append(f"{name}: this computer's DNS answers "
                         f"{', '.join(sorted(mine)) or 'nothing'}, the server's "
                         f"{', '.join(sorted(theirs))} (a VPN or DNS filter here?); "
                         "using the server's answer too")
        return mine | theirs

    return resolve


def override_resolver(overrides: dict[str, Any]) -> Resolver:
    """Test-only resolver (env=fakevps): answers exactly ``overrides``, nothing else."""
    table = {k.lower(): str(v) for k, v in overrides.items()}

    async def resolve(name: str) -> set[str]:
        hit = table.get(name.lower())
        return {hit} if hit else set()

    return resolve


def resolver_for(cfg: ProvisionConfig) -> Resolver:
    return override_resolver(cfg.dns_overrides) if cfg.env == "fakevps" else system_resolver


async def candidates(cfg: ProvisionConfig, resolve: Resolver) -> tuple[list[Candidate],
                                                                        list[str]]:
    """The chain for this server, plus plain notes on what was left out and why."""
    ip = cfg.public_address
    if ip is None:  # pragma: no cover - rejected by ProvisionConfig
        raise ProvisionError("no public IP for the hostname chain")
    want = str(ip)
    out: list[Candidate] = []
    notes: list[str] = []
    if cfg.site_address:
        got = await resolve(cfg.site_address)
        if want in got:
            out.append(Candidate("domain", cfg.site_address))
        else:
            seen = ", ".join(sorted(got)) or "nothing"
            notes.append(f"{cfg.site_address} points to {seen}, not {want}; using a fallback "
                         "name now (change the hostname in the panel once DNS is set)")
    sslip = sslip_name(ip)
    if sslip is not None:
        if want in await resolve(sslip):
            out.append(Candidate("sslip", sslip))
        else:
            notes.append(f"{sslip} does not resolve to {want} from this computer")
    out.append(Candidate("ip", str(ip)))
    return out, notes


def issuers(cfg: ProvisionConfig, cand: Candidate) -> list[Issuer]:
    """Staging (if configured) then production, for this candidate."""
    profile = IP_PROFILE if cand.kind == "ip" else None
    out = []
    if cfg.acme_staging_ca:
        out.append(Issuer("staging", cfg.acme_staging_ca,
                          STAGING_ROOT if cfg.acme_staging_root else None, profile))
    out.append(Issuer("production", cfg.acme_ca or LE_PRODUCTION,
                      PRODUCTION_ROOT if cfg.acme_root else None, profile))
    return out


def production_ca(cfg: ProvisionConfig) -> str:
    return cfg.acme_ca or LE_PRODUCTION


def chain_global(cand: Candidate, email: str | None) -> str:
    """Global options for the chain (``$acme_global`` in the template). The issuer itself
    goes into the site block (``site_tls``). For an IP: clients send no SNI, and Caddy
    would otherwise pick the certificate by the local address, which behind a provider's
    NAT (or a port forward) is not the public IP."""
    lines = [f"email {email}"] if email else []
    if cand.kind == "ip":
        lines.append(f"default_sni {cand.name}")
    return "\n\t".join(lines) if lines else "# ACME issuer: see the site block"


def site_tls(issuer: Issuer) -> str:
    """The site's ``tls`` block. Site-level on purpose: Caddy gives IP addresses its
    internal CA unless the site names an issuer (a global ``cert_issuer`` is not enough)."""
    lines = ["tls {", "\tissuer acme {", f"\t\tdir {issuer.ca}"]
    if issuer.root:
        lines.append(f"\t\ttrusted_roots {CADDY_DIR}/{issuer.root}")
    if issuer.profile:
        lines.append(f"\t\tprofile {issuer.profile}")
    lines += ["\t}", "}"]
    return "\n".join(lines)


# --------------------------------------------------------------------------- CA answers
FailureKind = Literal["rate_limited", "refused", "other"]
_RATE = re.compile(r"rateLimited|HTTP 429|too many (?:certificates|new orders|failed)", re.I)
_REFUSED = re.compile(r"acme:error:(?:dns|rejectedIdentifier|caa|unsupportedIdentifier)|"
                      r"NXDOMAIN|no valid A records|SERVFAIL|invalidProfile", re.I)


def classify(error: str) -> FailureKind:
    """What a CA refusal means for the chain: next candidate, or stop."""
    if _RATE.search(error):
        return "rate_limited"
    if _REFUSED.search(error):
        return "refused"
    return "other"


def caddy_events(log_text: str, name: str) -> tuple[bool, str | None]:
    """(obtained, last error) for ``name`` from Caddy's JSON log lines."""
    obtained, error = False, None
    for line in log_text.splitlines():
        start = line.find("{")
        if start < 0:
            continue
        try:
            item = json.loads(line[start:])
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("identifier") != name:
            continue
        msg = str(item.get("msg", ""))
        if "obtained successfully" in msg:
            obtained = True
        elif "could not get certificate" in msg or msg == "job failed":
            error = str(item.get("error") or msg)
    return obtained, error


def issuer_key(ca: str) -> str:
    """certmagic's storage folder for an ACME CA (``ACMEIssuer.IssuerKey``)."""
    u = urlsplit(ca)
    key = u.netloc
    if u.path and u.path != "/":
        key += "-" + u.path.strip("/")
    key = key.lower().replace(":", "-").replace("/", "-")
    return re.sub(r"[^a-z0-9_.@-]", "", key)


def storage_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_.@-]", "", name.lower().replace(":", "-"))


class Fallback(Exception):
    """This candidate cannot get a certificate now; try the next one."""

    def __init__(self, kind: FailureKind, reason: str) -> None:
        super().__init__(reason)
        self.kind = kind


def now_utc() -> datetime:
    return datetime.now(UTC)

"""Egress policy: which runner (by source subnet) may reach which host names (ARCH §4.8).

Policy file (JSON, written by the orchestrator):
  {"rules": [{"source": "10.214.0.16/28", "instance": "mail_work",
              "hosts": ["imap.example.com:993", "*.example.org"]}],
   "allow_private": []}
Host entries are exact names or one-label wildcards (``*.example.org`` matches
``a.example.org``, not ``a.b.example.org`` nor ``example.org``). An entry without a port
allows any TCP port on that name (the owner approves hosts, not ports: a mail connector's
``{config.imap_host}`` is reached on its configured port, ADR 0029); ``name:port`` pins one.
IP literals are never accepted here (CIDR entries are firewall rules, not proxy rules).
Resolved addresses in private, loopback, link-local, CGNAT, multicast or reserved ranges are
refused unless listed in ``allow_private`` (test registries only).
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

IPNet = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddr = ipaddress.IPv4Address | ipaddress.IPv6Address
LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
NAME_RE = re.compile(rf"^(\*\.)?{LABEL}(\.{LABEL})*$")
CGNAT = ipaddress.ip_network("100.64.0.0/10")


class PolicyError(ValueError):
    pass


def normalize_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class HostRule:
    name: str  # exact name, or "*.<suffix>"
    ports: frozenset[int] | None  # None = any port

    @classmethod
    def parse(cls, entry: str) -> HostRule:
        entry = normalize_host(entry)
        name, port = entry, None
        if ":" in entry:
            name, p = entry.rsplit(":", 1)
            if not p.isdigit() or not 0 < int(p) < 65536:
                raise PolicyError(f"bad port in {entry!r}")
            port = int(p)
        if is_ip_literal(name) or not NAME_RE.match(name):
            raise PolicyError(f"not a host name: {entry!r}")
        return cls(name, frozenset({port}) if port else None)

    def matches(self, host: str, port: int) -> bool:
        if not 0 < port < 65536 or (self.ports is not None and port not in self.ports):
            return False
        if self.name.startswith("*."):
            suffix = self.name[1:]
            if not host.endswith(suffix):
                return False
            head = host[: -len(suffix)]
            return bool(head) and "." not in head
        return host == self.name


@dataclass(frozen=True)
class SourceRule:
    source: IPNet
    instance: str
    hosts: tuple[HostRule, ...]


@dataclass
class Policy:
    rules: list[SourceRule] = field(default_factory=list)
    allow_private: list[IPNet] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Policy:
        rules = []
        for r in data.get("rules", []) or []:
            assert isinstance(r, dict)
            rules.append(SourceRule(ipaddress.ip_network(str(r["source"])), str(r["instance"]),
                                    tuple(HostRule.parse(str(h)) for h in r.get("hosts", []))))
        priv = [ipaddress.ip_network(str(n))
                for n in data.get("allow_private", []) or []]
        return cls(rules, priv)

    def rule_for(self, peer: str) -> SourceRule | None:
        try:
            addr = ipaddress.ip_address(peer)
        except ValueError:
            return None
        for r in self.rules:
            if addr.version == r.source.version and addr in r.source:
                return r
        return None

    def host_allowed(self, rule: SourceRule, host: str, port: int) -> bool:
        host = normalize_host(host)
        if is_ip_literal(host) or not NAME_RE.match(host) or host.startswith("*."):
            return False
        return any(h.matches(host, port) for h in rule.hosts)

    def address_allowed(self, addr: IPAddr) -> bool:
        if any(addr.version == n.version and addr in n for n in self.allow_private):
            return True
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            return self.address_allowed(addr.ipv4_mapped)
        bad = (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
               or addr.is_reserved or addr.is_unspecified
               or (addr.version == 4 and addr in CGNAT))
        return not bad


class PolicyFile:
    """Reloads the policy when the file's mtime changes; a broken file keeps the last good one
    (or an empty, deny-all policy at start)."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.mtime: float | None = None
        self.policy = Policy()

    def current(self) -> Policy:
        try:
            m = self.path.stat().st_mtime
        except OSError:
            return self.policy
        if m != self.mtime:
            try:
                self.policy = Policy.from_dict(json.loads(self.path.read_text()))
                self.mtime = m
            except (ValueError, KeyError, AssertionError, OSError):
                pass
        return self.policy

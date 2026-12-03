"""Egress plumbing: subnet allocation, the egress-proxy policy and host firewall rule files.

``allow`` runners (and install containers) get their own /28 from ``allow_pool``; the
proxy identifies a client by that source subnet. CIDR entries become firewall accept rules
applied on the host by ``deploy/docker-user.rules`` from the files written here (the
orchestrator never runs iptables itself).
"""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

IPv4Net = ipaddress.IPv4Network


class PoolExhausted(Exception):
    pass


def allocate(pool: str, prefix: int, used: Iterable[str]) -> str:
    """First free subnet of ``prefix`` in ``pool`` that overlaps none of ``used``."""
    p = ipaddress.ip_network(pool)
    taken = [ipaddress.ip_network(u, strict=False) for u in used]
    for sub in p.subnets(new_prefix=prefix):
        if not any(sub.version == t.version and sub.overlaps(t) for t in taken):  # type: ignore[arg-type]
            return str(sub)
    raise PoolExhausted(f"no free /{prefix} left in {pool}")


def gateway_of(subnet: str) -> str:
    return str(next(ipaddress.ip_network(subnet).hosts()))


@dataclass(frozen=True)
class ProxyRule:
    source: str
    instance: str
    hosts: tuple[str, ...]


def policy_json(rules: Iterable[ProxyRule], allow_private: Iterable[str]) -> str:
    return json.dumps({"rules": [{"source": r.source, "instance": r.instance,
                                  "hosts": list(r.hosts)} for r in sorted(
                                      rules, key=lambda r: r.source)],
                       "allow_private": sorted(allow_private)}, indent=1, sort_keys=True)


def firewall_rules(instance: str, subnet: str, cidrs: Iterable[str], serial: str = "0") -> str:
    """Content of ``<state_dir>/<instance>.rules``, read by ``deploy/docker-user.rules``.
    After applying, the script writes ``serial`` into ``<instance>.applied`` (the ack)."""
    lines = [f"# selfmcp egress rules for instance {instance}", f"subnet {subnet}",
             f"serial {serial}"]
    lines += [f"accept {c}" for c in sorted(set(cidrs))]
    return "\n".join(lines) + "\n"


class FirewallFiles:
    """Writes one rule file per allow runner; a host unit applies them (``firewall=host``)."""

    def __init__(self, state_dir: str, enabled: bool) -> None:
        self.dir = Path(state_dir)
        self.enabled = enabled

    def write(self, instance: str, subnet: str, cidrs: Iterable[str]) -> str | None:
        """Write the rule file; returns the serial the host unit acks (None: disabled)."""
        if not self.enabled:
            return None
        self.dir.mkdir(parents=True, exist_ok=True)
        serial = secrets.token_hex(8)
        tmp = self.dir / f".{instance}.rules.tmp"
        tmp.write_text(firewall_rules(instance, subnet, cidrs, serial))
        os.replace(tmp, self.dir / f"{instance}.rules")
        return serial

    def applied(self, instance: str, serial: str) -> bool:
        try:
            return (self.dir / f"{instance}.applied").read_text().strip() == serial
        except OSError:
            return False

    def remove(self, instance: str) -> None:
        if self.enabled:
            (self.dir / f"{instance}.rules").unlink(missing_ok=True)
            (self.dir / f"{instance}.applied").unlink(missing_ok=True)


def host_allowed(allowed: Iterable[str], entry: str) -> bool:
    """Is ``entry`` (``name[:port]``) covered by an allow-list of names / one-label wildcards
    (``*.example.org`` covers ``a.example.org`` only)? A listed port must match."""
    name, _, port = entry.lower().partition(":")
    for a in allowed:
        an, _, ap = a.lower().partition(":")
        if ap and ap != port:
            continue
        if an.startswith("*."):
            suffix = an[1:]
            head = name[: -len(suffix)] if name.endswith(suffix) else ""
            if head and "." not in head:
                return True
        elif an == name:
            return True
    return False

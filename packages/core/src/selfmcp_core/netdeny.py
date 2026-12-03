"""One deny list for outbound connections (ARCH §4.8, §5.1).

Used by the orchestrator (CIDR rules of a runner), the egress proxy (addresses a host name
resolves to) and the CIMD fetcher (client metadata documents), so the three never drift.

Standard library only and imports nothing else from ``selfmcp_core``: the egress-proxy and
orchestrator images install core with ``--no-deps`` for this module alone (a test checks it).

- ``address_denied(addr)``: a resolved address must never be connected to. IPv4 inside
  IPv6 (``::ffff:a.b.c.d``, NAT64 ``64:ff9b::/96``) is judged by the embedded IPv4; 6to4
  (``2002::/16``), Teredo (``2001::/32``) and local-use NAT64 (``64:ff9b:1::/48``) can embed
  any IPv4, metadata and private ranges included, so they are always denied.
- ``network_denied(net)``: a CIDR rule overlapping any internal, host, metadata, special or
  translation range. Documentation ranges (TEST-NET, ``2001:db8::/32``) grant nothing and
  stay usable in tests.
- ``host_problem(name)``: a host rule name (``{config.x}`` values included) that points at
  internal names, shorthand/integer IPv4, or a whole top-level domain.
"""

from __future__ import annotations

import ipaddress
import re

IPAddr = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNet = ipaddress.IPv4Network | ipaddress.IPv6Network

_V4 = (
    "0.0.0.0/8",        # "this network"
    "10.0.0.0/8",
    "100.64.0.0/10",    # CGNAT
    "127.0.0.0/8",
    "169.254.0.0/16",   # link-local, cloud metadata
    "172.16.0.0/12",
    "192.0.0.0/24",     # IETF protocol assignments
    "192.88.99.0/24",   # 6to4 relay anycast
    "192.168.0.0/16",
    "198.18.0.0/15",    # benchmarking
    "224.0.0.0/3",      # multicast, reserved, broadcast
)
_V6 = (
    "::/8",             # unspecified, loopback, IPv4-compatible, IPv4-mapped
    "64:ff9b::/96",     # NAT64 well-known prefix
    "64:ff9b:1::/48",   # NAT64 local use
    "100::/64",         # discard
    "2001::/32",        # Teredo
    "2001:2::/48",      # benchmarking
    "2002::/16",        # 6to4
    "fc00::/7",         # unique local
    "fe80::/10",        # link-local
    "fec0::/10",        # site-local (deprecated)
    "ff00::/8",         # multicast
)
DENY_NETS: tuple[IPNet, ...] = tuple(ipaddress.ip_network(n) for n in _V4 + _V6)

NAT64_WKP = ipaddress.IPv6Network("64:ff9b::/96")
# Always denied, whatever IPv4 they embed (or claim to).
_TUNNELS = tuple(ipaddress.IPv6Network(n) for n in ("2002::/16", "2001::/32", "64:ff9b:1::/48"))

# Names that only resolve locally (RFC 6761/6762/8375, common LAN suffixes).
# ``.test`` and ``.example`` (RFC 2606) stay allowed: tests use them, and they never resolve
# on public DNS; the resolved-address check (egress proxy, ``PinnedTransport``, CIMD) is
# the real guard wherever a name is connected to.
INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".invalid",
                     ".intranet", ".corp", ".private", ".home", ".svc", ".cluster.local")
# Second-level labels under a country code that act as public suffixes (``*.co.uk``).
_SLD_SUFFIX = frozenset({"co", "com", "net", "org", "gov", "edu", "ac", "or", "ne", "go",
                         "gob", "mil", "nic", "ltd", "plc", "sch"})
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_NUMERIC = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")


def parse_address(value: str | IPAddr) -> IPAddr | None:
    if isinstance(value, ipaddress.IPv4Address | ipaddress.IPv6Address):
        return value
    try:
        return ipaddress.ip_address(value.strip().strip("[]").split("%", 1)[0])
    except ValueError:
        return None


def embedded_ipv4(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """IPv4 an IPv6 address stands for: IPv4-mapped or NAT64 well-known prefix."""
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    if addr in NAT64_WKP:
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return None


def address_denied(value: str | IPAddr) -> bool:
    """True when nothing may connect to this address. Unparseable input is denied."""
    addr = parse_address(value)
    if addr is None:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        if any(addr in n for n in _TUNNELS):
            return True
        v4 = embedded_ipv4(addr)
        if v4 is not None:
            return address_denied(v4)
    if any(addr.version == n.version and addr in n for n in DENY_NETS):
        return True
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved or addr.is_unspecified
                or not addr.is_global)


def network_denied(net: IPNet) -> bool:
    """True when a CIDR rule overlaps a denied range (any prefix length)."""
    return any(net.version == n.version and net.overlaps(n)  # type: ignore[arg-type]
               for n in DENY_NETS)


def host_problem(name: str, *, internal_ok: bool = False) -> str | None:
    """Why ``name`` (``host``, ``*.suffix``; no port) is not a public host rule, or None.

    ``internal_ok`` lets single-label and local-suffix names through (the orchestrator's own
    test registries reach Docker service names; the egress proxy still refuses any private
    address they resolve to). Integer/shorthand IPv4 and whole-TLD wildcards never pass.
    """
    h = name.strip().lower().rstrip(".")
    wildcard = h.startswith("*.")
    base = h[2:] if wildcard else h
    if not base or len(base) > 253:
        return "empty or too long"
    if parse_address(base) is not None:
        return "an IP literal, not a host name"
    labels = base.split(".")
    if not all(_LABEL.match(lbl) for lbl in labels):
        return "not a host name"
    if all(_NUMERIC.match(lbl) for lbl in labels):
        return "a numeric IPv4 form, not a host name"
    if labels[-1].isdigit():
        return "numeric top-level domain"
    if wildcard and len(labels) < 2:
        return "a wildcard over a whole top-level domain"
    if wildcard and len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _SLD_SUFFIX:
        return "a wildcard over a whole public suffix"
    if internal_ok:
        return None
    if len(labels) < 2 or base == "localhost" or ("." + base).endswith(INTERNAL_SUFFIXES):
        return "an internal name"
    return None

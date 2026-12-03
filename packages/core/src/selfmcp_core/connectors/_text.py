"""Small shared validators: names, hosts, networks, templates, hidden characters."""

from __future__ import annotations

import ipaddress
import re
import unicodedata

from selfmcp_core.netdeny import INTERNAL_SUFFIXES

# Same rule as the connector registry (WS-C3); to move into ``contracts`` (one constant).
CONNECTOR_ID = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
SLOT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
CONFIG_NAME = SLOT_NAME
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_]{0,39}(\.[a-z][a-z0-9_]{0,39}){0,4}$")
HOST_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
TEMPLATE_REF = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\.([a-zA-Z_][a-zA-Z0-9_]*)\}")
NPM_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]{0,213}$")
PYPI_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,198}[A-Za-z0-9])?$")
OCI_REPO = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::\d{1,5})?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*$")
OCI_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
OCI_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA_HEX = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

# Volume mount paths: the orchestrator's allow-list (selfmcp_orchestrator.models); to move
# into ``contracts`` so both read one constant.
VOLUME_PATH_PREFIXES = ("/var/lib/", "/data/")
VOLUME_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_VOLUME_PATH_CHARS = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")


def volume_path_ok(path: str) -> bool:
    segs = path.split("/")
    return (path.startswith(VOLUME_PATH_PREFIXES) and ".." not in segs and "//" not in path
            and bool(_VOLUME_PATH_CHARS.match(path)) and path.rstrip("/") not in (
                "/var/lib", "/data"))


# Characters that hide text from a human reviewer: every format character (Cf: bidi
# controls, zero-width, soft hyphen, invisible operators, tag characters), controls other
# than newline/tab, variation selectors and the blank Hangul fillers.
_HIDDEN = {0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800}
_HIDDEN_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF), (0xE0000, 0xE007F))


def hidden_chars(text: str) -> list[str]:
    """Return the code points in ``text`` that a reviewer could not see."""
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        cat = unicodedata.category(ch)
        if (cat == "Cf" or (cat == "Cc" and ch not in "\n\t") or cp in _HIDDEN
                or any(a <= cp <= b for a, b in _HIDDEN_RANGES)):
            out.append(f"U+{cp:04X}")
    return out


def is_hostname(host: str, *, wildcard: bool = False) -> bool:
    """Lower-case DNS name with at least two labels; ``*.`` prefix only if ``wildcard``."""
    if wildcard and host.startswith("*."):
        host = host[2:]
    if not host or len(host) > 253 or host != host.lower():
        return False
    labels = host.split(".")
    if len(labels) < 2 or labels[-1].isdigit():
        return False
    return all(HOST_LABEL.match(lbl) for lbl in labels)


# Documentation ranges (RFC 5737, RFC 3849): never routed, so allowing them grants nothing;
# accepted so fixtures and docs need no real addresses.
DOC_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32"))


def global_network(entry: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    """Parse a CIDR/address that is publicly routable; ``None`` if not a network at all.

    Raises ``ValueError`` for a network that is private, loopback, link-local, multicast,
    reserved, CGNAT or ULA: those are never allowed as egress targets (ARCH §4.8).
    """
    try:
        net = ipaddress.ip_network(entry, strict=True)
    except ValueError:
        if "/" in entry or entry.replace(".", "").isdigit() or ":" in entry:
            raise ValueError(f"bad network {entry!r}") from None
        return None
    if net.prefixlen == 0:
        raise ValueError(f"{entry}: the whole address space is not an allow-list entry")
    for d in DOC_NETWORKS:
        if net.version == d.version and net.subnet_of(d):  # type: ignore[arg-type]
            return net
    first, last = net.network_address, net.broadcast_address
    for addr in (first, last):
        if not addr.is_global or addr.is_multicast or addr.is_reserved:
            raise ValueError(f"{entry}: not a public network")
    return net


_NUMERIC_LABEL = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")
_INTERNAL_SUFFIXES = INTERNAL_SUFFIXES


def _inet_aton(h: str) -> int | None:
    """BSD ``inet_aton``: 1-4 parts, each decimal, octal (leading 0) or hex (0x); the last
    part fills the remaining bytes. Pure parsing, no lookup."""
    parts = h.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    nums: list[int] = []
    for p in parts:
        try:
            if p.startswith("0x"):
                nums.append(int(p[2:] or "0", 16))
            elif len(p) > 1 and p.startswith("0"):
                nums.append(int(p, 8))
            else:
                nums.append(int(p, 10))
        except ValueError:
            return None
    *head, last = nums
    if any(n > 255 for n in head) or last >= 1 << (8 * (4 - len(head))):
        return None
    out = 0
    for n in head:
        out = out << 8 | n
    return out << (8 * (4 - len(head))) | last


def internal_host(host: str) -> bool:
    """``localhost``, local-only suffixes, and IP literals that are not public.

    Offline check only, on template text (``{config.x}`` is not filled yet). Where the app
    connects, the filled URL and every resolved address are checked again
    (``selfmcp_server.connectors.remote_net``, ``auth.cimd``; runners go through the egress
    proxy).
    """
    h = host.strip("[]").lower().rstrip(".")
    if not h or h == "localhost" or h.endswith(_INTERNAL_SUFFIXES):
        return True
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        if all(_NUMERIC_LABEL.match(lbl) for lbl in h.split(".")):
            # Shorthand IPv4 forms the resolver accepts (127.1, 0177.0.0.1, 0x7f.1):
            # parse them the way inet_aton does; unparseable ones are refused.
            num = _inet_aton(h)
            return num is None or not ipaddress.IPv4Address(num).is_global
        return "." not in h  # single-label names resolve through local search domains
    return not addr.is_global


def template_refs(text: str) -> list[tuple[str, str]]:
    """``{config.x}`` / ``{secret.y}`` references in a template string."""
    return [(m.group(1), m.group(2)) for m in TEMPLATE_REF.finditer(text)]


def slug(text: str, *, max_len: int = 40) -> str:
    """Connector-id slug: lower case, ``[a-z0-9-]``, starts with a letter."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not s or not s[0].isalpha():
        s = "c-" + s
    return s[:max_len].rstrip("-") or "connector"


def config_name(text: str) -> str:
    """Config property / secret slot name from an env var, header or variable name."""
    s = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "v_" + s
    return s[:40].rstrip("_") or "value"

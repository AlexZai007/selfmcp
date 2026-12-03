"""Telegram's published network ranges: the connector's whole egress allow-list.

The run container has no DNS (ARCH §4.8, egress ``allow`` with CIDR entries only), so
MTProto goes to datacenter addresses directly and the Bot API is reached at a pinned
address with the TLS certificate still checked against its host name.

``CIDRS`` must equal ``network.hosts`` in ``selfmcp.connector.yaml`` (a test checks it).
Source: the list Telegram publishes at core.telegram.org/resources/cidr.txt (IPv4 part;
IPv6 runner networks are not available yet, ADR 0029).
"""

from __future__ import annotations

import ipaddress

CIDRS: tuple[str, ...] = (
    "91.108.56.0/22", "91.108.4.0/22", "91.108.8.0/22", "91.108.16.0/22",
    "91.108.12.0/22", "149.154.160.0/20", "91.105.192.0/23", "91.108.20.0/22",
    "185.76.151.0/24",
)
BOT_API_HOST = "api.telegram.org"
BOT_API_ADDRS: tuple[str, ...] = ("149.154.167.220",)  # inside CIDRS; checked at import

_NETS = tuple(ipaddress.ip_network(c) for c in CIDRS)


def in_ranges(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in n for n in _NETS)


assert all(in_ranges(a) for a in BOT_API_ADDRS)

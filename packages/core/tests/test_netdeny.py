"""One shared deny list (M2a review #5, #6; ADR 0031): the orchestrator, the egress proxy and
the CIMD fetcher refuse the same addresses, including IPv4 hidden in 6to4 and NAT64."""

from __future__ import annotations

import ast
import ipaddress
import sys
from pathlib import Path

import pytest

from selfmcp_core import netdeny

pytestmark = pytest.mark.security

DENIED = [
    "10.0.0.1", "172.16.5.4", "192.168.1.1", "127.0.0.1", "0.0.0.0", "100.64.1.1",
    "169.254.169.254", "192.0.0.10", "198.18.0.1", "224.0.0.1", "255.255.255.255",
    "::", "::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "fd00::1", "fe80::1",
    "fec0::1", "ff02::1",
    "2002:a9fe:a9fe::1",        # 6to4 of 169.254.169.254 (metadata)
    "2002:a00:1::",             # 6to4 of 10.0.0.1
    "2002:808:808::",           # 6to4 of a public address: tunnels are denied outright
    "64:ff9b::a9fe:a9fe",       # NAT64 of 169.254.169.254
    "64:ff9b::a00:1",           # NAT64 of 10.0.0.1
    "64:ff9b::7f00:1",          # NAT64 of 127.0.0.1
    "64:ff9b:1::a00:1",         # NAT64 local-use prefix
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
    "nonsense",
]
ALLOWED = ["93.184.215.14", "1.1.1.1", "2606:4700:4700::1111", "64:ff9b::808:808"]


@pytest.mark.parametrize("ip", DENIED)
def test_denied_everywhere(ip: str) -> None:
    assert netdeny.address_denied(ip)
    assert not pytest.importorskip("selfmcp_server.auth.cimd").is_public_ip(ip)
    pol = pytest.importorskip("selfmcp_egress_proxy.policy")
    addr = netdeny.parse_address(ip)
    if addr is not None:
        assert not pol.Policy().address_allowed(addr)


@pytest.mark.parametrize("ip", ALLOWED)
def test_public_allowed_everywhere(ip: str) -> None:
    assert not netdeny.address_denied(ip)
    assert pytest.importorskip("selfmcp_server.auth.cimd").is_public_ip(ip)
    pol = pytest.importorskip("selfmcp_egress_proxy.policy")
    assert pol.Policy().address_allowed(ipaddress.ip_address(ip))


@pytest.mark.parametrize("cidr", ["2002::/16", "2002:a9fe::/32", "64:ff9b::/96",
                                  "64:ff9b::a9fe:0/112", "2001::/32", "::ffff:0:0/96",
                                  "169.254.0.0/16", "10.0.0.0/8", "fec0::/10"])
def test_orchestrator_cidr_rules_use_the_shared_list(cidr: str) -> None:
    assert netdeny.network_denied(ipaddress.ip_network(cidr))
    models = pytest.importorskip("selfmcp_orchestrator.models")
    with pytest.raises(ValueError):
        models.Network(egress="allow", cidrs=(cidr,))


def test_documentation_ranges_stay_usable_for_tests() -> None:
    models = pytest.importorskip("selfmcp_orchestrator.models")
    assert models.Network(egress="allow", cidrs=("203.0.113.0/24",)).cidrs


def test_egress_allow_private_still_wins_for_mapped_addresses() -> None:
    pol = pytest.importorskip("selfmcp_egress_proxy.policy")
    p = pol.Policy.from_dict({"rules": [], "allow_private": ["10.1.0.0/16"]})
    assert p.address_allowed(ipaddress.ip_address("::ffff:10.1.2.3"))
    assert not p.address_allowed(ipaddress.ip_address("2002:a01:203::"))


def test_module_is_standard_library_only() -> None:
    """The egress-proxy image installs core with --no-deps for this module alone."""
    tree = ast.parse(Path(netdeny.__file__).read_text())
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)
             for a in n.names}
    names |= {n.module.split(".")[0] for n in ast.walk(tree)
              if isinstance(n, ast.ImportFrom) and n.module}
    assert names <= set(sys.stdlib_module_names) | {"__future__"}, names


# ---------------------------------------------------------------- #6 host names

@pytest.mark.parametrize("name", ["localhost", "db", "redis", "db.internal", "x.local",
                                  "nas.lan", "printer.home.arpa", "app.localhost",
                                  "2130706433", "0x7f000001", "0x7f.1", "127.1", "017700000001",
                                  "*.com", "*.internal", "1.2.3.4", "a.b.123", "", "-a.com"])
def test_internal_or_numeric_host_names_refused(name: str) -> None:
    assert netdeny.host_problem(name) is not None


@pytest.mark.parametrize("name", ["imap.example.com", "*.example.org", "smtp.mail.example.net",
                                  "123.example.com"])
def test_public_host_names_pass(name: str) -> None:
    assert netdeny.host_problem(name) is None


def test_internal_ok_still_refuses_numeric_and_tld_wildcards() -> None:
    assert netdeny.host_problem("verdaccio", internal_ok=True) is None
    for bad in ("2130706433", "0x7f.1", "*.com"):
        assert netdeny.host_problem(bad, internal_ok=True) is not None

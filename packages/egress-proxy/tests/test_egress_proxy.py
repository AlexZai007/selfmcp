"""Egress proxy: policy matching and a real CONNECT / plain-HTTP round trip on loopback."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import sys
from pathlib import Path

import httpx
import pytest

from selfmcp_egress_proxy import EgressProxy, HostRule, Policy, PolicyFile
from selfmcp_egress_proxy.policy import PolicyError


@pytest.mark.parametrize(("rule", "host", "port", "ok"), [
    ("api.example.com", "api.example.com", 443, True),
    ("api.example.com", "API.example.com.", 443, False),  # normalized by the caller
    # no port in the entry: any port (IMAP 993, SMTP 465/587 of a typed mail host, ADR 0029)
    ("imap.example.com", "imap.example.com", 993, True),
    ("smtp.example.com", "smtp.example.com", 587, True),
    ("api.example.com", "api.example.com", 0, False),
    ("api.example.com:993", "api.example.com", 993, True),
    ("api.example.com:993", "api.example.com", 443, False),
    ("*.example.org", "a.example.org", 443, True),
    ("*.example.org", "a.b.example.org", 443, False),
    ("*.example.org", "example.org", 443, False),
    ("*.example.org", "evilexample.org", 443, False),
])
def test_host_rule(rule, host, port, ok):
    assert HostRule.parse(rule).matches(host, port) is ok


@pytest.mark.parametrize("bad", ["10.0.0.1", "[::1]", "*.*.example.org", "a..b", "x:99999",
                                 "-a.example.org", ""])
def test_bad_rules_rejected(bad):
    with pytest.raises(PolicyError):
        HostRule.parse(bad)


def policy(**kw) -> Policy:
    return Policy.from_dict({"rules": [{"source": "10.214.0.16/28", "instance": "mail_a",
                                        "hosts": ["imap.example.com:993"]}], **kw})


def test_source_and_address_checks():
    p = policy()
    r = p.rule_for("10.214.0.18")
    assert r and r.instance == "mail_a"
    assert p.rule_for("10.214.0.40") is None and p.rule_for("garbage") is None
    assert p.host_allowed(r, "IMAP.example.com", 993)
    assert not p.host_allowed(r, "10.0.0.1", 993)
    for bad in ["169.254.169.254", "10.1.2.3", "127.0.0.1", "100.64.0.1", "::1", "fe80::1",
                "::ffff:10.0.0.1", "0.0.0.0"]:
        assert not p.address_allowed(ipaddress.ip_address(bad)), bad
    assert p.address_allowed(ipaddress.ip_address("93.184.215.14"))
    assert policy(allow_private=["10.1.0.0/16"]).address_allowed(ipaddress.ip_address("10.1.2.3"))


def test_policy_file_reload_keeps_last_good(tmp_path):
    f = tmp_path / "p.json"
    pf = PolicyFile(f)
    assert pf.current().rules == []  # missing file: deny all
    f.write_text(json.dumps({"rules": [{"source": "10.0.0.0/8", "instance": "x", "hosts": []}]}))
    assert len(pf.current().rules) == 1
    import os
    f.write_text("{broken")
    os.utime(f, (1, 1))
    assert len(pf.current().rules) == 1


@pytest.fixture
async def origin():
    async def on(r, w):
        await r.readuntil(b"\r\n\r\n")
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nConnection: close\r\n\r\norigin")
        await w.drain()
        w.close()
    srv = await asyncio.start_server(on, "127.0.0.1", 0)
    yield srv.sockets[0].getsockname()[1]
    srv.close()


async def start_proxy(tmp_path, hosts, allow_private):
    f = tmp_path / "policy.json"
    f.write_text(json.dumps({"rules": [{"source": "127.0.0.0/8", "instance": "t",
                                        "hosts": hosts}], "allow_private": allow_private}))
    proxy = EgressProxy(PolicyFile(f))
    srv = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    return proxy, srv, srv.sockets[0].getsockname()[1]


async def test_plain_http_through_proxy(tmp_path, origin):
    proxy, srv, port = await start_proxy(tmp_path, [f"localhost:{origin}"], ["127.0.0.0/8"])
    async with httpx.AsyncClient(proxy=f"http://127.0.0.1:{port}") as c:
        r = await c.get(f"http://localhost:{origin}/x?q=1")
        assert r.status_code == 200 and r.text == "origin"
        r = await c.get(f"http://127.0.0.1:{origin}/")  # IP literal: never via names
        assert r.status_code == 403
    assert proxy.stats == {"allowed": 1, "denied": 1}
    srv.close()


async def test_connect_through_proxy_and_denials(tmp_path, origin):
    _proxy, srv, port = await start_proxy(tmp_path, [f"localhost:{origin}"], [])
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(f"CONNECT localhost:{origin} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await w.drain()
    line = await r.readline()
    assert b"403" in line  # loopback is a blocked address without allow_private
    w.close()
    srv.close()
    _proxy, srv, port = await start_proxy(tmp_path, [f"localhost:{origin}"], ["127.0.0.0/8"])
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(f"CONNECT localhost:{origin} HTTP/1.1\r\n\r\n".encode())
    await w.drain()
    assert b"200" in await r.readline()
    await r.readline()
    w.write(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
    await w.drain()
    assert (await r.read()).endswith(b"origin")
    w.close()
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(b"CONNECT other.example.com:443 HTTP/1.1\r\n\r\n")
    await w.drain()
    assert b"403" in await r.readline()
    w.close()
    srv.close()


def test_proxy_imports_stdlib_only():
    import ast

    src = Path(__file__).parents[1] / "src" / "selfmcp_egress_proxy"
    for py in src.glob("*.py"):
        for node in ast.walk(ast.parse(py.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                top = n.split(".")[0]
                # selfmcp_core.netdeny is the one core module allowed: stdlib-only itself
                # (packages/core/tests/test_netdeny.py), installed with --no-deps.
                assert top in ("selfmcp_egress_proxy", "__future__") or \
                    n == "selfmcp_core.netdeny" or top in sys.stdlib_module_names, n

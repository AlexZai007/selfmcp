"""Pure unit tests: scopes, crypto, redirects, IP classification, rate limits, guard."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from selfmcp_core.clock import FrozenClock
from selfmcp_server.auth import scopes as sc
from selfmcp_server.auth.cimd import is_public_ip
from selfmcp_server.auth.crypto import (
    ServerKey,
    b64url,
    new_token,
    parse_duration,
    pkce_ok,
    token_hash,
    valid_challenge,
)
from selfmcp_server.auth.guard import OriginGuardMiddleware, origin_of
from selfmcp_server.auth.ratelimit import Lockout, SlidingWindow
from selfmcp_server.auth.redirects import redirect_matches, valid_redirect_uri

from .conftest import pkce_pair


def test_scope_grant_rules():
    full, ro = sc.PRESETS["full"], sc.PRESETS["read-only"]
    assert "mcp" in full and "admin" not in full and "mcp" not in ro
    assert sc.grant(full, frozenset()) == full
    assert sc.grant(ro, frozenset({"mcp"})) == ro
    assert sc.grant(full, frozenset({"notes:read", "bogus"})) == {"notes:read"}
    assert sc.grant(ro, frozenset({"notes:read", "notes:write"})) == {"notes:read"}
    with pytest.raises(sc.ScopeError):
        sc.grant(ro, frozenset({"send"}))
    with pytest.raises(sc.ScopeError):
        sc.grant(full, frozenset({"admin"}))
    with pytest.raises(sc.ScopeError):
        sc.preset_scopes("root")


def test_tokens_and_hash():
    t = new_token("static")
    assert t.startswith("smcp_st_") and len(t) > 40
    assert token_hash(t) == token_hash(t) and len(token_hash(t)) == 32
    assert new_token("access") != new_token("access")


def test_pkce():
    v, c = pkce_pair()
    assert valid_challenge(c) and pkce_ok(v, c)
    assert not pkce_ok(v + "x", c)
    assert not pkce_ok("short", b64url(b"x" * 32))
    assert not valid_challenge("plain-value")


@pytest.mark.parametrize(("text", "secs"), [("90d", 90 * 86400), ("12h", 43200), ("2w", 1209600),
                                            ("30m", 1800), ("45s", 45)])
def test_durations(text, secs):
    assert parse_duration(text) == timedelta(seconds=secs)


@pytest.mark.parametrize("bad", ["", "90", "d", "1y", "-5d", "5 days"])
def test_bad_durations(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_server_key(tmp_path: Path):
    k = ServerKey(tmp_path / "secrets" / "server.key")
    blob = k.encrypt(b"totp-secret", b"aad")
    assert k.decrypt(blob, b"aad") == b"totp-secret"
    assert (tmp_path / "secrets" / "server.key").stat().st_size == 32
    signed = k.sign({"a": 1})
    assert k.unsign(signed) == {"a": 1}
    body, _, mac = signed.partition(".")
    assert k.unsign(b64url(b'{"a":2}') + "." + mac) is None
    assert k.unsign(body + ".AAAA") is None and k.unsign("garbage") is None
    assert ServerKey(tmp_path / "secrets" / "server.key").unsign(signed) == {"a": 1}
    assert ServerKey(tmp_path / "other.key").unsign(signed) is None


def test_redirect_rules():
    assert valid_redirect_uri("https://app.example/cb")
    assert valid_redirect_uri("http://127.0.0.1/callback")
    assert valid_redirect_uri("http://localhost:3000/cb")
    assert valid_redirect_uri("http://[::1]:9/cb")
    for bad in ("http://app.example/cb", "https://app.example/cb#frag", "javascript:alert(1)",
                "https://user:pw@app.example/cb", "ftp://x.example/", "http://127.0.0.1:99999/"):
        assert not valid_redirect_uri(bad), bad
    assert redirect_matches("http://127.0.0.1/callback", "http://127.0.0.1:53682/callback")
    assert redirect_matches("http://localhost:1/cb", "http://localhost:2/cb")
    assert not redirect_matches("http://127.0.0.1/callback", "http://127.0.0.1:5/other")
    assert not redirect_matches("http://127.0.0.1/cb", "http://localhost/cb")
    assert not redirect_matches("https://app.example/cb", "https://app.example:444/cb")
    assert not redirect_matches("https://app.example/cb", "https://app.example/cb2")


@pytest.mark.parametrize("ip", [
    "10.0.0.1", "172.16.5.4", "192.168.1.1", "127.0.0.1", "0.0.0.0", "100.64.1.1",
    "169.254.169.254", "::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "fd00::1", "fe80::1",
    "64:ff9b::a00:1", "2002:a00:1::", "224.0.0.1", "192.0.2.1", "255.255.255.255", "nonsense"])
def test_non_public_ips(ip):
    assert not is_public_ip(ip)


def test_public_ip_accepted():
    assert is_public_ip("1.1.1.1") and is_public_ip("2606:4700:4700::1111")


def test_sliding_window_and_lockout():
    clock = FrozenClock()
    w = SlidingWindow(2, 60, clock)
    assert w.hit("a") and w.hit("a") and not w.hit("a") and w.hit("b")
    assert w.retry_after("a") == pytest.approx(60)
    clock.advance(timedelta(seconds=61))
    assert w.hit("a")
    lk = Lockout(after=3, base_s=2, max_s=10, clock=clock)
    for _ in range(2):
        lk.failure("ip")
    assert lk.retry_after("ip") == 0
    lk.failure("ip")
    assert lk.retry_after("ip") == pytest.approx(2)
    lk.failure("ip")
    assert lk.retry_after("ip") == pytest.approx(4)
    for _ in range(10):
        lk.failure("ip")
    assert lk.retry_after("ip") == pytest.approx(10)
    lk.success("ip")
    assert lk.retry_after("ip") == 0


def test_origin_of():
    assert origin_of("https://Host.Example:443/x") == "https://host.example"
    assert origin_of("http://127.0.0.1:8000/") == "http://127.0.0.1:8000"
    assert origin_of("null") != origin_of("https://host.example")


def test_origin_guard():
    app = FastAPI()

    @app.post("/oauth/authorize")
    def ok() -> dict[str, str]:
        return {"ok": "yes"}

    @app.post("/oauth/token")
    def tok() -> dict[str, str]:
        return {"ok": "yes"}

    app.add_middleware(OriginGuardMiddleware, public_url="https://self.example")
    c = TestClient(app)
    good = {"Origin": "https://self.example", "Sec-Fetch-Site": "same-origin"}
    assert c.post("/oauth/authorize", headers=good).status_code == 200
    for bad in ({}, {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
                {"Origin": "https://self.example", "Sec-Fetch-Site": "same-site"},
                {"Origin": "https://self.example"}, {"Sec-Fetch-Site": "same-origin"},
                {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
                {"Origin": "https://self.example.evil.example",
                 "Sec-Fetch-Site": "same-origin"}):
        assert c.post("/oauth/authorize", headers=bad).status_code == 403, bad
    assert c.post("/oauth/token").status_code == 200  # machine endpoint: not guarded

"""Review fixes: browser Origin on consent, HSTS, scope gate, proxy-aware limits, CIMD
limits + GC, shared TOTP replay guard, code-reuse revocation, last_ip."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

import pyotp
import pytest

from selfmcp_core.contracts import Principal
from selfmcp_server.auth import scopes as sc
from selfmcp_server.auth.clientip import parse_networks, resolve_client_ip
from selfmcp_server.auth.clients import ClientError, ClientRegistry
from selfmcp_server.auth.owner import OwnerAuth
from selfmcp_server.auth.store import MemoryAuthStore

from .conftest import BASE, SAME_ORIGIN, ShiftClock, config, pkce_pair
from .flows import FLOWS
from .test_oauth import exchange, full_grant

PROXY = ("10.0.0.2", 40000)           # the reverse proxy on a private network
CLIENT_A = "203.0.113.7"              # TEST-NET-3
CLIENT_B = "198.51.100.9"             # TEST-NET-2
NULL_ORIGIN_POLICIES = {"no-referrer"}  # browsers then send "Origin: null" on a form POST


def _params(client_id: str, redirect: str, base: str = BASE, **over: str) -> dict[str, str]:
    _, challenge = pkce_pair()
    p = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
         "code_challenge": challenge, "code_challenge_method": "S256", "state": "st",
         "resource": f"{base}/mcp"}
    p.update(over)
    return p


def _xff(ip: str) -> dict[str, str]:
    return {**SAME_ORIGIN, "X-Forwarded-For": ip}


# ---------------------------------------------------------------- consent headers
def test_consent_referrer_policy_keeps_origin(make_harness):
    """``no-referrer`` makes Chrome/Firefox send ``Origin: null`` on the consent POST."""
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    params = _params(reg["client_id"], "http://127.0.0.1/cb")
    r, _ = h.open_consent(params)
    policy = r.headers["referrer-policy"]
    assert policy not in NULL_ORIGIN_POLICIES
    assert policy in ("same-origin", "strict-origin", "strict-origin-when-cross-origin")
    done = h.approve(params)
    assert done.status_code == 302
    assert done.headers["referrer-policy"] == "no-referrer"  # nothing leaks to the client
    # What a browser would send under a null-ing policy is (still) refused by the guard.
    assert h.approve(params, headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"}
                     ).status_code == 403


def test_hsts_on_https_only(make_harness):
    h = make_harness(public_url="https://hub.example")
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    r = h.client.get("/oauth/authorize?" + urlencode(
        _params(reg["client_id"], "http://127.0.0.1/cb", base="https://hub.example")))
    assert r.status_code == 200
    assert r.headers["strict-transport-security"].startswith("max-age=")
    plain = make_harness()
    reg = plain.register(redirect_uris=["http://127.0.0.1/cb"])
    r, _ = plain.open_consent(_params(reg["client_id"], "http://127.0.0.1/cb"))
    assert "strict-transport-security" not in r.headers


# ---------------------------------------------------------------- scope gate
def _principal(scopes: frozenset[str], kind: str = "owner") -> Principal:
    return Principal(connection_id=uuid.uuid4(), client_family="other", client_label="t",
                     mode="compact", scopes=scopes, token_kind="static", kind=kind)  # type: ignore[arg-type]


@pytest.mark.parametrize(("preset", "effect", "ns", "ok"), [
    ("full", "read", None, True), ("full", "write", None, True), ("full", "send", None, True),
    ("full", None, None, True),
    ("read-only", "read", None, True), ("read-only", "read", "notes", True),
    ("read-only", "write", None, False), ("read-only", "write", "notes", False),
    ("read-only", "send", None, False), ("read-only", None, None, False),
])
def test_preset_effect_gate(preset, effect, ns, ok):
    assert sc.principal_allows(_principal(sc.PRESETS[preset]), effect, ns) is ok


def test_narrowed_scopes_gate():
    assert sc.allows(frozenset({"notes:read"}), "read", "notes")
    assert not sc.allows(frozenset({"notes:read"}), "read", "media")
    assert sc.allows(frozenset({"notes:write"}), "write", "notes")
    assert not sc.allows(frozenset({"notes:write"}), "write", "crm")
    assert sc.allows(frozenset({"tools"}), "write")
    assert not sc.allows(frozenset({"tools"}), "send")
    assert sc.allows(frozenset({"tools", "send"}), "send")
    assert not sc.principal_allows(_principal(frozenset({"mcp"}), kind="guest"), "read")


def test_read_only_token_principal_is_gated(make_harness):
    h = make_harness()
    tok = h.static_token(preset="read-only")
    row = h.call(h.svc.lookup, tok)
    p = h.svc.principal(row)
    assert sc.principal_allows(p, "read")
    assert not sc.principal_allows(p, "write") and not sc.principal_allows(p, "send")


# ---------------------------------------------------------------- client address
def test_resolve_client_ip():
    nets = parse_networks(["10.0.0.0/8", "::1/128"])
    assert resolve_client_ip("10.0.0.2", f"{CLIENT_A}", nets) == CLIENT_A
    assert resolve_client_ip("10.0.0.2", f"{CLIENT_B}, {CLIENT_A}", nets) == CLIENT_A
    assert resolve_client_ip("10.0.0.2", f"{CLIENT_A}, 10.0.0.3", nets) == CLIENT_A
    assert resolve_client_ip("10.0.0.2", f"{CLIENT_A}:5000", nets) == CLIENT_A
    assert resolve_client_ip("10.0.0.2", "junk", nets) == "10.0.0.2"
    assert resolve_client_ip("10.0.0.2", None, nets) == "10.0.0.2"
    assert resolve_client_ip(CLIENT_B, CLIENT_A, nets) == CLIENT_B  # untrusted peer
    assert resolve_client_ip("10.0.0.2", CLIENT_A, ()) == "10.0.0.2"
    assert resolve_client_ip(None, CLIENT_A, nets) == "unknown"


def test_lockout_buckets_per_forwarded_client(make_harness):
    h = make_harness(peer=PROXY, lockout_base_s=600)
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    params = _params(reg["client_id"], "http://127.0.0.1/cb")
    for _ in range(5):
        assert h.approve(params, password="nope", headers=_xff(CLIENT_A)).status_code == 401
    assert h.approve(params, headers=_xff(CLIENT_A)).status_code == 429
    assert h.approve(params, headers=_xff(f"{CLIENT_B}, {CLIENT_A}")).status_code == 429
    assert h.approve(params, headers=_xff(CLIENT_B)).status_code == 302


def test_forwarded_header_ignored_from_untrusted_peer(make_harness):
    h = make_harness(peer=(CLIENT_B, 40000), lockout_base_s=600)
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    params = _params(reg["client_id"], "http://127.0.0.1/cb")
    for _ in range(5):
        assert h.approve(params, password="nope", headers=_xff(CLIENT_A)).status_code == 401
    assert h.approve(params, headers=_xff("192.0.2.200")).status_code == 429


def test_dcr_limit_per_forwarded_client(make_harness):
    h = make_harness(peer=PROXY, dcr_per_ip_per_hour=1)
    body = {"redirect_uris": ["http://127.0.0.1/cb"]}
    assert h.client.post("/oauth/register", json=body, headers=_xff(CLIENT_A)).status_code == 201
    assert h.client.post("/oauth/register", json=body, headers=_xff(CLIENT_A)).status_code == 429
    assert h.client.post("/oauth/register", json=body, headers=_xff(CLIENT_B)).status_code == 201


def test_last_ip_recorded_for_bearer_use(make_harness):
    h = make_harness(peer=PROXY)
    tok = h.static_token()
    r = h.client.get("/mcp/", headers={"Authorization": f"Bearer {tok}",
                                       "X-Forwarded-For": CLIENT_A})
    assert r.status_code == 200
    conns = h.call(h.svc.store.list_connections)
    assert [c.last_ip for c in conns] == [CLIENT_A]


# ---------------------------------------------------------------- CIMD limits and GC
def test_cimd_fetch_rate_limit_per_ip(make_harness):
    h = make_harness(cimd_per_ip_per_hour=2)
    urls = [f"https://c{i}.example/meta.json" for i in range(3)]
    for u in urls:
        h.web.serve(u, {"client_id": u, "redirect_uris": ["http://127.0.0.1/cb"]})
    for u in urls[:2]:
        h.open_consent(_params(u, "http://127.0.0.1/cb"))
    r = h.client.get("/oauth/authorize?" + urlencode(_params(urls[2], "http://127.0.0.1/cb")))
    assert r.status_code == 400 and "too many" in r.text
    assert len(h.web.requests) == 2
    h.open_consent(_params(urls[0], "http://127.0.0.1/cb"))  # cached: no fetch, still works
    h.clock.advance(timedelta(hours=1, seconds=1))
    h.open_consent(_params(urls[2], "http://127.0.0.1/cb"))


class _SlowFetcher:
    def __init__(self) -> None:
        self.active = self.peak = 0

    async def fetch(self, url: str) -> dict[str, Any]:
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        return {"client_id": url, "redirect_uris": ["http://127.0.0.1/cb"]}


async def test_cimd_fetch_concurrency_cap():
    fetcher = _SlowFetcher()
    reg = ClientRegistry(MemoryAuthStore(), fetcher, config(cimd_concurrency=2),  # type: ignore[arg-type]
                         ShiftClock())
    await asyncio.gather(*(reg.get(f"https://c{i}.example/m.json", ip=f"192.0.2.{i}")
                           for i in range(8)))
    assert fetcher.peak == 2


async def test_cimd_limit_without_cache_raises():
    reg = ClientRegistry(MemoryAuthStore(), _SlowFetcher(), config(cimd_per_ip_per_hour=1),  # type: ignore[arg-type]
                         ShiftClock())
    await reg.get("https://a.example/m.json", ip=CLIENT_A)
    with pytest.raises(ClientError):
        await reg.get("https://b.example/m.json", ip=CLIENT_A)
    assert await reg.get("https://b.example/m.json", ip=CLIENT_B) is not None


def test_cimd_gc(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    used_id, _, _ = full_grant(h, FLOWS[0])  # CIMD client with a connection: kept
    stale = "https://stale.example/meta.json"
    h.web.serve(stale, {"client_id": stale, "redirect_uris": ["http://127.0.0.1/cb"]})
    h.open_consent(_params(stale, "http://127.0.0.1/cb"))
    assert h.call(h.svc.store.get_client, stale) is not None
    h.clock.advance(timedelta(hours=25))
    fresh = "https://fresh.example/meta.json"
    h.web.serve(fresh, {"client_id": fresh, "redirect_uris": ["http://127.0.0.1/cb"]})
    h.open_consent(_params(fresh, "http://127.0.0.1/cb"))  # a new CIMD row triggers GC
    assert h.call(h.svc.store.get_client, stale) is None
    assert h.call(h.svc.store.get_client, used_id) is not None
    assert h.call(h.svc.store.get_client, fresh) is not None


# ---------------------------------------------------------------- TOTP replay
def test_totp_replay_rejected_across_instances(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    params = _params(reg["client_id"], "http://127.0.0.1/cb")
    code = pyotp.TOTP(h.totp_secret).at(h.clock.now())
    assert h.approve(params, totp=code).status_code == 302
    assert h.approve(params, totp=code).status_code == 401  # same code again
    # Another worker / a restarted process shares only the store.
    other = OwnerAuth(h.svc.store, h.svc.key, h.svc.config, h.clock)
    owner = h.call(h.svc.store.get_owner)
    assert h.call(other.verify_totp, owner, code) is False
    h.clock.advance(timedelta(seconds=31))
    nxt = pyotp.TOTP(h.totp_secret).at(h.clock.now())
    assert h.call(other.verify_totp, owner, nxt) is True
    assert h.call(h.svc.owner.verify_totp, owner, nxt) is False


# ---------------------------------------------------------------- code reuse
def test_code_reuse_revokes_grant(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    cid, ru = reg["client_id"], "http://127.0.0.1:7/cb"
    code, verifier = h.authorize(cid, ru)
    first = exchange(h, cid, code, verifier, ru)
    assert first.status_code == 200
    tok = first.json()
    assert h.whoami(tok["access_token"]).status_code == 200
    again = exchange(h, cid, code, verifier, ru)
    assert again.json()["error"] == "invalid_grant"
    assert h.whoami(tok["access_token"]).status_code == 401
    assert h.token(grant_type="refresh_token", client_id=cid,
                   refresh_token=tok["refresh_token"]).json()["error"] == "invalid_grant"

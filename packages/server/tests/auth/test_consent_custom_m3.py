"""Consent presets after the M3 scope split (ARCH §5.3): Custom on the consent page, and
custom scopes + an upstream allow-list on static tokens."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest

from selfmcp_server.auth import scopes as sc

from .conftest import BASE, PASSWORD, SAME_ORIGIN, Harness, pkce_pair
from .flows import FLOWS
from .test_oauth import exchange, setup_client

pytestmark = [pytest.mark.m3]


def _consent(h: Harness, client_id: str, redirect: str, **extra: str):
    verifier, challenge = pkce_pair()
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
              "code_challenge": challenge, "code_challenge_method": "S256", "state": "s1",
              "resource": f"{BASE}/mcp", **extra}
    page, txn = h.open_consent(params)
    return page, txn, verifier


def _post(h: Harness, txn: str, **form):
    data = {"txn": txn, "password": PASSWORD, "totp": h.totp(), "action": "approve",
            "label": "", **form}
    return h.client.post("/oauth/authorize", data=data, headers=SAME_ORIGIN,
                         follow_redirects=False)


def test_consent_page_offers_the_three_presets(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _ = setup_client(h, FLOWS[0])
    page, _, _ = _consent(h, client_id, FLOWS[0].redirect_uri)
    assert re.findall(r'name="preset" value="([a-z-]+)"', page.text) == ["full", "read-only",
                                                                         "custom"]
    ticks = re.findall(r'name="scope"\s+value="([^"]+)"', page.text)
    assert ticks == [s for s, _ in sc.CUSTOM_CHOICES]
    assert "admin" not in ticks and "mcp" not in ticks and "device:facts" not in ticks
    assert not re.search(r'name="scope"\s+value="[^"]+"\s+checked', page.text)  # none ticked


def test_custom_preset_grants_exactly_what_was_ticked(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    flow = FLOWS[0]
    client_id, secret = setup_client(h, flow)
    _, txn, verifier = _consent(h, client_id, flow.redirect_uri)
    r = _post(h, txn, preset="custom", scope=["tools:read", "msg:read"])
    assert r.status_code == 302, r.text
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    tok = exchange(h, client_id, code, verifier, flow.redirect_uri, secret).json()
    assert tok["scope"] == "msg:read tools:read"
    who = h.whoami(tok["access_token"]).json()
    assert who["scopes"] == ["msg:read", "tools:read"]
    conn = h.call(h.svc.store.get_connection, __import__("uuid").UUID(who["connection_id"]))
    assert conn.preset == "custom"


def test_custom_is_narrowed_by_the_client_request(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    flow = FLOWS[0]
    client_id, secret = setup_client(h, flow)
    _, txn, verifier = _consent(h, client_id, flow.redirect_uri,
                                scope="tools:read notes:read")
    r = _post(h, txn, preset="custom", scope=["tools:read", "send", "tools"])
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    tok = exchange(h, client_id, code, verifier, flow.redirect_uri, secret).json()
    assert tok["scope"] == "tools:read"


@pytest.mark.parametrize("picked", [[], ["admin"], ["mcp"], ["device:facts"],
                                    ["tools:read", "root"]])
def test_custom_with_nothing_or_forbidden_scopes_issues_no_code(make_harness, picked):
    h = make_harness()
    h.bootstrap_owner()
    flow = FLOWS[0]
    client_id, _ = setup_client(h, flow)
    _, txn, _ = _consent(h, client_id, flow.redirect_uri)
    r = _post(h, txn, preset="custom", scope=picked)
    assert r.status_code == 400 and "location" not in r.headers
    assert re.search(r'name="preset" value="custom"\s+checked', r.text)
    assert h.call(h.svc.store.list_connections) == []


def test_unknown_preset_is_refused(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _ = setup_client(h, FLOWS[0])
    _, txn, _ = _consent(h, client_id, FLOWS[0].redirect_uri)
    assert _post(h, txn, preset="admin").status_code == 400


def test_presets_recorded_on_the_connection(make_harness):
    h = make_harness()
    for preset in ("full", "read-only"):
        h.static_token(label=preset, preset=preset)
    assert sorted(c.preset for c in h.call(h.svc.store.list_connections)) == ["full",
                                                                              "read-only"]


def test_static_token_custom_scopes_and_upstream_allow_list(make_harness):
    h = make_harness()
    issued = h.call(h.svc.create_static_token, label="narrow", preset="custom",
                    custom_scopes=["tools:read"], upstream_allow=["notes", "u_mail", "notes"])
    assert issued.connection.upstream_allow == ["notes", "u_mail"]
    assert issued.connection.preset == "custom"
    row = h.call(h.svc.lookup, issued.token)
    p = h.svc.principal(row)
    assert p.scopes == {"tools:read"} and p.upstream_allow == {"notes", "u_mail"}
    for bad in ({"preset": "custom"}, {"preset": "custom", "custom_scopes": ["admin"]},
                {"upstream_allow": ["x" * 90]}):
        with pytest.raises(ValueError):
            h.call(h.svc.create_static_token, label="bad", **bad)
    everything = h.call(h.svc.create_static_token, label="all", upstream_allow=[])
    assert everything.connection.upstream_allow is None  # empty = every upstream


# ---- per-connection upstream allow-list on the OAuth consent page (ADR 0041)

def test_consent_page_has_the_upstream_allow_list_field(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _ = setup_client(h, FLOWS[0])
    page, _, _ = _consent(h, client_id, FLOWS[0].redirect_uri)
    assert re.search(r'<input id="upstreams" name="upstreams"[^>]*value=""', page.text)


@pytest.mark.parametrize(("typed", "stored"), [("notes, mail_work notes", ["mail_work", "notes"]),
                                               ("", None), ("  ", None)])
def test_oauth_connection_gets_the_allow_list_from_consent(make_harness, typed, stored):
    h = make_harness()
    h.bootstrap_owner()
    flow = FLOWS[0]
    client_id, secret = setup_client(h, flow)
    _, txn, verifier = _consent(h, client_id, flow.redirect_uri)
    r = _post(h, txn, preset="read-only", upstreams=typed)
    assert r.status_code == 302, r.text
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    tok = exchange(h, client_id, code, verifier, flow.redirect_uri, secret).json()
    who = h.whoami(tok["access_token"]).json()
    conn = h.call(h.svc.store.get_connection, __import__("uuid").UUID(who["connection_id"]))
    assert conn.upstream_allow == stored
    p = h.svc.principal(h.call(h.svc.lookup, tok["access_token"]))
    assert p.upstream_allow == (frozenset(stored) if stored else None)


def test_malformed_allow_list_issues_no_code(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _ = setup_client(h, FLOWS[0])
    _, txn, _ = _consent(h, client_id, FLOWS[0].redirect_uri)
    r = _post(h, txn, preset="read-only", upstreams="x" * 90)
    assert r.status_code == 400 and "location" not in r.headers
    assert "allow-list" in r.text
    assert h.call(h.svc.store.list_connections) == []

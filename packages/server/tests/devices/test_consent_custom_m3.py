"""Custom preset through the two-step consent (login, then device picker): the ticked
scopes travel in the signed step-2 blob, never in a form field the browser could change."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from .conftest import BASE, PASSWORD, SAME_ORIGIN, H
from .test_consent_flow import CLAUDE_CODE_CIMD

pytestmark = [pytest.mark.m3, pytest.mark.devices]
REDIRECT = "http://localhost:5555/callback"


def test_custom_scopes_survive_the_device_step_and_cannot_be_widened(h: H) -> None:
    d = h.device("work-laptop")
    params, verifier = h.params(CLAUDE_CODE_CIMD, REDIRECT)
    _, txn = h.open(params)
    step1 = h.client.post("/oauth/authorize", headers=SAME_ORIGIN, data={
        "txn": txn, "password": PASSWORD, "totp": h.totp(), "preset": "custom",
        "scope": ["notes:read", "tools:read"], "mode": "compact", "label": "",
        "action": "approve"}, follow_redirects=False)
    assert step1.status_code == 200 and "Custom" in step1.text
    # step 2 tries to add scopes and switch the preset: both are ignored
    r = h.pick(txn, h.auth_field(step1), device=str(d.id), preset="full", scope="send")
    assert r.status_code == 302, r.text
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    tok = h.client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": CLAUDE_CODE_CIMD, "code": code,
        "code_verifier": verifier, "redirect_uri": REDIRECT,
        "resource": f"{BASE}/mcp"}).json()
    assert tok["scope"] == "notes:read tools:read"


def test_custom_with_nothing_ticked_stops_at_step_one(h: H) -> None:
    params, _ = h.params(CLAUDE_CODE_CIMD, REDIRECT)
    _, txn = h.open(params)
    r = h.login(txn, preset="custom")
    assert r.status_code == 400 and "pick at least one permission" in r.text
    assert 'name="auth"' not in r.text


def test_upstream_allow_list_survives_the_device_step_and_cannot_be_widened(h: H) -> None:
    """Typed on step 1, carried in the signed blob: a step-2 form field changes nothing."""
    import uuid

    d = h.device("work-laptop")
    params, verifier = h.params(CLAUDE_CODE_CIMD, REDIRECT)
    _, txn = h.open(params)
    step1 = h.client.post("/oauth/authorize", headers=SAME_ORIGIN, data={
        "txn": txn, "password": PASSWORD, "totp": h.totp(), "preset": "read-only",
        "upstreams": "notes mail_work", "mode": "compact", "label": "",
        "action": "approve"}, follow_redirects=False)
    assert step1.status_code == 200
    r = h.pick(txn, h.auth_field(step1), device=str(d.id), upstreams="")
    assert r.status_code == 302, r.text
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    tok = h.client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": CLAUDE_CODE_CIMD, "code": code,
        "code_verifier": verifier, "redirect_uri": REDIRECT,
        "resource": f"{BASE}/mcp"}).json()
    conns = [c for c in h.call(h.svc.store.list_connections) if c.oauth_client_id]
    assert [c.upstream_allow for c in conns] == [["mail_work", "notes"]]
    assert isinstance(conns[0].id, uuid.UUID) and tok["access_token"]

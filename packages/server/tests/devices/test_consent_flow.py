"""Consent with devices (ARCH §5.1, §5.5; ADR 0020 #27-#32, ADR 0021), memory and Postgres."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from selfmcp_server.devices.config import ConsentSettings

from .conftest import CLAUDE_CODE_CIMD, CLAUDE_WEB_CALLBACK, H

pytestmark = [pytest.mark.devices, pytest.mark.m2a]
LOOPBACK = "http://127.0.0.1:33418/callback"


def _selected_preset(html: str) -> str:
    m = re.search(r'name="preset" value="([a-z-]+)"\s+checked', html)
    assert m, html
    return m.group(1)


def test_official_app_preselects_full_and_says_what_official_means(h: H) -> None:
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    page, _ = h.open(params, **{"User-Agent": "ClaudeTest/1.0"})
    assert _selected_preset(page.text) == "full"  # ADR 0021
    assert "official app" in page.text
    assert "does not prove this connection is yours" in page.text
    assert "Only continue if you started this\nyourself in the last few minutes." in page.text
    assert "<dt>Browser</dt><dd>ClaudeTest/1.0</dd>" in page.text and "country:" in page.text
    assert "expires 10 minutes after" in page.text


def test_unverified_client_preselects_read_only(h: H) -> None:
    reg = h.register_client("Claude Code", LOOPBACK)
    params, _ = h.params(reg["client_id"], LOOPBACK)
    page, _ = h.open(params)
    assert _selected_preset(page.text) == "read-only"
    assert "Unverified app" in page.text and "official app" not in page.text


def test_read_only_policy_setting(make_h: Callable[..., H]) -> None:
    h = make_h(consent=ConsentSettings(default_policy="read_only"))
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    page, _ = h.open(params)
    assert _selected_preset(page.text) == "read-only"


def test_picker_only_after_login_and_has_no_default(h: H) -> None:
    d = h.device("work-laptop")
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    page, txn = h.open(params)
    assert "work-laptop" not in page.text  # device names only after the owner logged in
    step1 = h.login(txn)
    assert step1.status_code == 200
    assert '<option value="" selected disabled>' in step1.text
    assert f'<option value="{d.id}">work-laptop' in step1.text
    auth = h.auth_field(step1)
    r = h.pick(txn, auth)  # nothing chosen
    assert r.status_code == 400 and "Choose which device" in r.text
    csrf = h.client.cookies.get("selfmcp_csrf")
    r = h.pick(txn, auth, device=str(d.id))
    assert r.status_code == 302
    assert h.pick(txn, auth, device=str(d.id)).status_code == 403  # CSRF cookie cleared
    h.client.cookies.set("selfmcp_csrf", csrf)
    r = h.pick(txn, auth, device=str(d.id))  # even with the cookie back: single use
    assert r.status_code == 400 and "already used" in r.text


def test_connect_binds_existing_device_and_verified_flag(h: H) -> None:
    d = h.device("work-laptop")
    tok = h.connect(CLAUDE_CODE_CIMD, "http://localhost:5555/callback", device=str(d.id))
    body = h.whoami(tok["access_token"]).json()
    assert body["device"] == {"id": str(d.id), "name": "work-laptop", "kind": "computer"}
    assert body["client_verified"] is True and body["verified_family"] == "claude-code"
    assert body["principal_id"] == "owner"


def test_new_device_from_consent_and_account_surface(h: H) -> None:
    reg = h.register_client("claude.ai", CLAUDE_WEB_CALLBACK)
    params, _ = h.params(reg["client_id"], CLAUDE_WEB_CALLBACK)
    _, txn = h.open(params)
    step1 = h.login(txn)
    assert 'value="claude.ai account"' in step1.text  # suggested for claude.ai
    r = h.pick(txn, h.auth_field(step1), device="new", device_name="claude.ai account",
               device_kind="account_surface")
    assert r.status_code == 302
    devices = h.call(h.reg.list, "owner")
    assert [(x.name, x.kind) for x in devices] == [("claude.ai account", "account_surface")]


def test_duplicate_new_device_name_reoffers_picker(h: H) -> None:
    h.device("pc")
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    _, txn = h.open(params)
    step1 = h.login(txn)
    r = h.pick(txn, h.auth_field(step1), device="new", device_name="PC")
    assert r.status_code == 400 and "already exists" in r.text
    r2 = h.pick(txn, h.auth_field(r), device="new", device_name="pc-2")
    assert r2.status_code == 302


def test_second_consent_same_device_and_client_warns_never_revokes(h: H) -> None:
    d = h.device("work-laptop")
    first = h.connect(CLAUDE_CODE_CIMD, "http://localhost:5555/callback", device=str(d.id),
                      label="laptop cc")
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    _, txn = h.open(params)
    step1 = h.login(txn)
    assert "already has 1\nactive connection(s): laptop cc" in step1.text
    assert "already\nconnected: laptop cc" in step1.text
    r = h.pick(txn, h.auth_field(step1), device=str(d.id))
    assert r.status_code == 302
    assert h.whoami(first["access_token"]).status_code == 200


def test_trust_as_codex_binds_the_connection_not_the_family(h: H) -> None:
    d = h.device("pc")
    reg = h.register_client("Codex", LOOPBACK)
    params, verifier = h.params(reg["client_id"], LOOPBACK)
    _, txn = h.open(params)
    step1 = h.login(txn)
    assert 'name="trust_as" value="codex"' in step1.text
    r = h.pick(txn, h.auth_field(step1), device=str(d.id), trust_as="codex")
    assert r.status_code == 302
    trusted = _exchange(h, reg, params, verifier, r)
    assert h.whoami(trusted).json()["verified_family"] == "codex"
    # Another connection of the same DCR client without the tick stays unverified.
    other = h.connect(reg["client_id"], LOOPBACK, device=str(d.id))
    body = h.whoami(other["access_token"]).json()
    assert body["family"] == "codex" and body["verified_family"] is None


def test_trust_as_ignored_for_other_families(h: H) -> None:
    d = h.device("pc")
    reg = h.register_client("Claude Code", LOOPBACK)
    tok = h.connect(reg["client_id"], LOOPBACK, device=str(d.id), trust_as="claude-code")
    assert h.whoami(tok["access_token"]).json()["verified_family"] is None


def test_consent_page_expires_after_ten_minutes(h: H) -> None:
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    _, txn = h.open(params)
    h.clock.advance(timedelta(minutes=10, seconds=1))
    r = h.login(txn)
    assert r.status_code == 400 and "expired" in r.text


def test_revoked_or_foreign_device_cannot_be_picked(h: H) -> None:
    d = h.device("old")
    h.call(h.reg.revoke, d.id)
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    _, txn = h.open(params)
    step1 = h.login(txn)
    r = h.pick(txn, h.auth_field(step1), device=str(d.id))
    assert r.status_code == 400 and "not available" in r.text
    r = h.pick(txn, h.auth_field(r), device=str(uuid.uuid4()))
    assert r.status_code == 400


def test_without_devices_module_m1_flow_is_unchanged(make_h: Callable[..., H]) -> None:
    h = make_h(devices=False)
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    _, txn = h.open(params)
    r = h.login(txn)
    assert r.status_code == 302 and "code=" in r.headers["location"]


def _exchange(h: H, reg: dict[str, str], params: dict[str, str], verifier: str,
              r: object) -> str:
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]  # type: ignore[attr-defined]
    t = h.client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": reg["client_id"], "code": code,
        "code_verifier": verifier, "redirect_uri": params["redirect_uri"],
        "resource": params["resource"]})
    assert t.status_code == 200, t.text
    return str(t.json()["access_token"])


def test_dcr_with_claude_ai_callback_shows_return_address_not_its_name(h: H) -> None:
    """M2a review #3: verified by the redirect (codes only reach claude.ai), but the name
    the registrant chose is shown as unverified and never as the heading."""
    reg = h.register_client("SelfMCP Recovery Assistant", CLAUDE_WEB_CALLBACK)
    params, _ = h.params(reg["client_id"], CLAUDE_WEB_CALLBACK)
    page, _ = h.open(params)
    who = re.search(r'<span class="who">(.*?)</span>', page.text, re.S)
    assert who and "claude.ai (verified by its return address" in who.group(1)
    assert "SelfMCP Recovery" not in who.group(1)
    assert ("<dt>Name it reports</dt><dd>SelfMCP Recovery Assistant (chosen by the app, not "
            "verified)</dd>" in " ".join(page.text.split()))
    assert "<title>Connect claude.ai (verified by its return address" in page.text


def test_verified_cimd_name_is_not_labelled_unverified(h: H) -> None:
    params, _ = h.params(CLAUDE_CODE_CIMD, "http://localhost:5555/callback")
    page, _ = h.open(params)
    assert "(chosen by the app, not verified)" not in page.text

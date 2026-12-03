"""Session, CSRF + Origin + Sec-Fetch-Site (S15), headers and the sign-in page."""

from __future__ import annotations

import re
from datetime import timedelta

import httpx
import pytest

from .conftest import ORIGIN, PASSWORD, SAME_ORIGIN, Env, csrf_of, flash_of

pytestmark = [pytest.mark.m3, pytest.mark.panel]

GETS = ["/panel/", "/panel/inbox", "/panel/connect", "/panel/setup", "/panel/activity",
        "/panel/devices", "/panel/advanced", "/panel/advanced/connections",
        "/panel/advanced/analytics", "/panel/advanced/settings", "/panel/inbox/badge"]


def unsafe_routes(env: Env) -> list[str]:
    out = []
    for r in env.panel.router.routes:
        if "POST" in getattr(r, "methods", ()):
            out.append(re.sub(r"\{[a-z_]+\}", "x", r.path))  # type: ignore[attr-defined]
    return sorted(out)


async def test_every_screen_needs_the_owner_session(env: Env) -> None:
    for path in GETS:
        r = await env.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/panel/login", path
    r = await env.client.get("/panel/inbox/badge", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["hx-redirect"] == "/panel/login"
    for path in unsafe_routes(env):
        if path == "/panel/login":
            continue
        r = await env.client.post(path, data={}, headers=SAME_ORIGIN)
        assert r.status_code == 401, path


async def test_cross_site_post_is_rejected_on_every_unsafe_route(full: Env) -> None:
    routes = unsafe_routes(full)
    assert len(routes) >= 30
    before = (len(full.approvals.challenges), dict(full.outbox.drafts["d_qz1"].__dict__),
              len(full.panel.pending))
    bad_headers = [
        {},  # no Origin at all
        {"Origin": "https://evil.example.test", "Sec-Fetch-Site": "same-origin"},
        {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
        {"Origin": ORIGIN, "Sec-Fetch-Site": "same-site"},  # sslip.io neighbours (F13)
        {"Origin": ORIGIN},
        {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
        {"Origin": ORIGIN.replace("https://", "http://"), "Sec-Fetch-Site": "same-origin"},
    ]
    for path in routes:
        for headers in bad_headers:
            r = await full.post(path, {"action": "start"}, headers=headers)
            assert r.status_code == 403, (path, headers)
        # right origin, session cookie, but no / wrong CSRF token
        for token in ("", "0" * 64):
            if path == "/panel/login":
                continue
            r = await full.post(path, csrf=token)
            assert r.status_code == 403, (path, token)
    assert before == (len(full.approvals.challenges),
                      dict(full.outbox.drafts["d_qz1"].__dict__), len(full.panel.pending))
    assert await full.vault.status() and not (await full.vault.status()).locked


async def test_csrf_token_belongs_to_one_session(owner: Env) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=owner.app),
                                 base_url=ORIGIN) as other:
        owner.clock.advance(timedelta(seconds=31))  # a new TOTP step
        page = await owner.sign_in(other)
        foreign = csrf_of(page.text)
    assert foreign != owner.csrf
    r = await owner.post("/panel/vault/lock", csrf=foreign)
    assert r.status_code == 403
    assert not (await owner.vault.status()).locked


async def test_get_never_acts(full: Env) -> None:
    for path in unsafe_routes(full):
        r = await full.get(path)
        # a GET on an action path is not routed, or (login, confirm) only shows a page
        assert r.status_code in (200, 303, 404, 405, 410), path
    assert full.outbox.drafts["d_qz1"].status == "pending"
    assert not full.approvals.log and not (await full.vault.status()).locked


async def test_headers_and_cookie(env: Env) -> None:
    r = await env.get("/panel/login")
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe" not in csp and "script-src 'self'" in csp
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "same-origin"  # keeps Origin on our own posts
    assert r.headers["strict-transport-security"].startswith("max-age=")
    assert "<script>" not in r.text and "style=" not in r.text and "onclick" not in r.text
    r = await env.client.post("/panel/login", data={"password": PASSWORD, "totp": env.totp},
                              headers=SAME_ORIGIN)
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-selfmcp=") and "HttpOnly" in cookie
    assert "Secure" in cookie and "Path=/" in cookie and "Domain" not in cookie


async def test_pages_have_no_inline_script_or_style(full: Env) -> None:
    for path in GETS[:-1]:
        text = (await full.get(path)).text
        assert not re.search(r"<script(?![^>]*\bsrc=)", text), path
        assert not re.search(r"\sstyle=|\son[a-z]+=|javascript:", text), path


async def test_sign_in_wrong_then_throttled(env: Env) -> None:
    r = await env.get("/panel/login")
    assert r.status_code == 200 and 'name="password"' in r.text
    for _ in range(5):
        r = await env.client.post("/panel/login", data={"password": "no", "totp": "000000"},
                                  headers=SAME_ORIGIN)
        assert r.status_code == 403 and "set-cookie" not in r.headers
    r = await env.client.post("/panel/login", data={"password": PASSWORD, "totp": env.totp},
                              headers=SAME_ORIGIN)
    assert r.status_code == 429 and "retry-after" in r.headers
    assert env.login.attempts == 5  # the right password was not even checked


async def test_sign_in_right_password_wrong_code(env: Env) -> None:
    r = await env.client.post("/panel/login", data={"password": PASSWORD, "totp": "000000"},
                              headers=SAME_ORIGIN)
    assert r.status_code == 403
    assert (await env.get("/panel/")).status_code == 303


async def test_session_ends_on_sign_out_expiry_and_revoke_all(owner: Env) -> None:
    assert (await owner.get("/panel/")).status_code == 200
    assert (await owner.get("/panel/login")).status_code == 303  # already signed in
    r = await owner.post("/panel/logout")
    assert r.status_code == 303
    assert (await owner.get("/panel/")).status_code == 303

    await _again(owner)
    owner.clock.advance(timedelta(hours=12, seconds=1))
    assert (await owner.get("/panel/")).status_code == 303

    await _again(owner)
    r = await owner.post("/panel/advanced/settings/sessions/revoke-all")
    assert r.headers["location"] == "/panel/login"
    assert (await owner.get("/panel/")).status_code == 303


async def _again(env: Env) -> None:
    env.client.cookies.clear()
    env.clock.advance(timedelta(seconds=31))
    await env.sign_in()


async def test_big_form_and_static_files(owner: Env) -> None:
    r = await owner.post("/panel/connect/paste", {"text": "x" * (300 * 1024)})
    assert r.status_code == 413
    for name in ("panel.js", "panel.css", "htmx.min.js", "icon.svg"):
        r = await owner.get(f"/panel/static/{name}")
        assert r.status_code == 200 and r.headers["x-content-type-options"] == "nosniff"
    for name in ("..%2Fcore.py", ".hidden", "nope.js", "%2e%2e%2fi18n.py"):
        assert (await owner.get(f"/panel/static/{name}")).status_code == 404
    r = await owner.get("/panel/sw.js")
    assert r.headers["service-worker-allowed"] == "/panel/"
    r = await owner.get("/panel/manifest.webmanifest")
    assert r.json()["start_url"] == "/panel/" and r.json()["scope"] == "/panel/"


async def test_unwired_panel_says_so_instead_of_failing(tmp_path) -> None:
    from fastapi import FastAPI

    from selfmcp_core.clock import FrozenClock
    from selfmcp_core.testing.m3_fakes import FakePanelSessions
    from selfmcp_server.panel import PanelDeps, PanelSettings, build_panel

    from .conftest import OWNER_ID

    clock = FrozenClock()
    sessions = FakePanelSessions(clock=clock)
    panel = build_panel(PanelDeps(public_url="http://localhost:8000", clock=clock,
                                  settings=PanelSettings(push=False), sessions=sessions))
    app = FastAPI()
    app.include_router(panel.router)
    value, _ = await sessions.create(OWNER_ID, "passkey")
    origin = {"Origin": "http://localhost:8000", "Sec-Fetch-Site": "same-origin"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://localhost:8000") as c:
        r = await c.get("/panel/login")
        assert r.status_code == 200 and "strict-transport-security" not in r.headers
        r = await c.post("/panel/login", data={"password": "x", "totp": "1"}, headers=origin)
        assert r.status_code == 503
        c.cookies.set("selfmcp_panel", value)
        for path in GETS:
            assert (await c.get(path)).status_code == 200, path
        token = csrf_of((await c.get("/panel/")).text)
        r = await c.post("/panel/devices/add", data={"csrf": token, "name": "x"},
                         headers=origin)
        assert flash_of(r) == "device_bad_name"
        r = await c.post("/panel/advanced/connections/revoke-all", data={"csrf": token},
                         headers=origin)
        assert flash_of(r) == "connection_gone"

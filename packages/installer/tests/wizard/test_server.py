"""The local wizard server (ARCH §13.2, S19): 127.0.0.1 only, Host/Origin checks, one-time
URL token swapped for an HttpOnly cookie, CSRF, no secret echoed, strict CSP."""

from __future__ import annotations

import asyncio
import re

import httpx
import pytest

from selfmcp_installer.contracts import Choice, Form, FormField
from selfmcp_installer.wizard.server import COOKIE, TOKEN_TTL, WebWizard

pytestmark = pytest.mark.m5
PORT = 48123
ORIGIN = f"http://127.0.0.1:{PORT}"
SECRET = "typed-" + "secret-value-123"

FORM = Form(id="owner.password", phase="owner", title="Your owner password", fields=(
    FormField(name="password", kind="secret", label="Password"),
    FormField(name="mode", kind="choice", label="Mode", default="simple",
              choices=(Choice(value="simple", label="Simple"),
                       Choice(value="advanced", label="Advanced", disabled=True))),
    FormField(name="saved", kind="confirm", label="Saved"),
    FormField(name="words", kind="retype_words", label="Words", positions=(3, 7)),
    FormField(name="note", kind="text", label="Note", required=False),
    FormField(name="link", kind="info", label="Link", default="https://hub.example.test/x"),
))


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def client(w: WebWizard, host: str = f"127.0.0.1:{PORT}") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),
                             base_url=f"http://{host}", follow_redirects=False)


async def signed_in(w: WebWizard) -> httpx.AsyncClient:
    c = client(w)
    path = w.mint_url().removeprefix(ORIGIN)
    r = await c.get(path)
    assert r.status_code == 303 and COOKIE in r.cookies
    return c


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m
    return m.group(1)


def post_headers(origin: str = ORIGIN) -> dict[str, str]:
    return {"Origin": origin}


async def test_token_is_single_use_and_sets_httponly_cookie() -> None:
    w = WebWizard(port=PORT)
    url = w.mint_url()
    assert url.startswith(ORIGIN + "/")
    c = client(w)
    path = url.removeprefix(ORIGIN)
    r = await c.get(path)
    assert r.status_code == 303 and r.headers["location"] == "/"
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=strict" in sc
    r2 = await client(w).get(path)
    assert r2.status_code == 403 and "already used" in r2.text
    assert w.sessions == 1


async def test_expired_token_refused() -> None:
    clock = Clock()
    w = WebWizard(port=PORT, clock=clock)
    path = w.mint_url().removeprefix(ORIGIN)
    clock.t += TOKEN_TTL + 1
    assert (await client(w).get(path)).status_code == 403


async def test_wrong_host_and_no_session_refused() -> None:
    w = WebWizard(port=PORT)
    path = w.mint_url().removeprefix(ORIGIN)
    assert (await client(w, "evil.example.test").get(path)).status_code == 421
    assert (await client(w, f"127.0.0.1:{PORT + 1}").get("/")).status_code == 421
    assert (await client(w).get("/")).status_code == 401
    ok = await client(w, f"localhost:{PORT}").get(path)  # localhost works too
    assert ok.status_code == 303


async def test_security_headers() -> None:
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    r = await c.get("/")
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "script-src" not in csp  # no script at all
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "DENY"


async def test_form_roundtrip_secret_stays_secret() -> None:
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    task = asyncio.create_task(w.ask(FORM))
    await asyncio.sleep(0)
    page = (await c.get("/")).text
    assert "Your owner password" in page and 'type="password"' in page
    assert 'href="https://hub.example.test/x"' in page and 'rel="noopener noreferrer"' in page
    assert "disabled" in page
    csrf = csrf_of(page)
    data = {"csrf": csrf, "password": SECRET, "mode": "simple", "saved": "on",
            "words.0": " cabin ", "words.1": "orbit"}
    r = await c.post("/form/owner.password", data=data, headers=post_headers())
    assert r.status_code == 303
    a = await asyncio.wait_for(task, 1)
    assert a.secret("password") == SECRET and SECRET not in repr(a)
    assert a.values["words"] == ("cabin", "orbit") and a.flag("saved")


async def test_invalid_answers_reshow_form_without_echoing_secret() -> None:
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    task = asyncio.create_task(w.ask(FORM))
    await asyncio.sleep(0)
    csrf = csrf_of((await c.get("/")).text)
    bad = {"csrf": csrf, "password": SECRET, "mode": "advanced", "saved": "on",
           "words.0": "a", "words.1": "b"}  # a disabled choice
    await c.post("/form/owner.password", data=bad, headers=post_headers())
    page = (await c.get("/")).text
    assert "not an offered choice" in page and SECRET not in page
    assert not task.done()
    task.cancel()


@pytest.mark.parametrize("origin", ["", "http://evil.example.test", f"http://127.0.0.1:{PORT+1}"])
async def test_post_needs_same_origin(origin: str) -> None:
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    task = asyncio.create_task(w.ask(FORM))
    await asyncio.sleep(0)
    csrf = csrf_of((await c.get("/")).text)
    headers = {"Origin": origin} if origin else {}
    r = await c.post("/form/owner.password", data={"csrf": csrf}, headers=headers)
    assert r.status_code == 403 and not task.done()
    task.cancel()


async def test_post_needs_csrf() -> None:
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    task = asyncio.create_task(w.ask(FORM))
    await asyncio.sleep(0)
    r = await c.post("/form/owner.password", data={"csrf": "x", "password": SECRET},
                     headers=post_headers())
    assert r.status_code == 403 and not task.done()
    task.cancel()


async def test_needs_user_page_and_retry() -> None:
    hits: list[int] = []
    w = WebWizard(port=PORT, on_retry=lambda: hits.append(1),
                  status=lambda: "RUNNING: provision (4/13)")
    c = await signed_in(w)
    page = (await c.get("/")).text
    # a human page, not the raw status line the installing agent reads
    assert 'http-equiv="refresh"' in page and "RUNNING:" not in page
    assert "updates by itself" in page
    await w.needs_user("open ports 80 and 443 in your provider's firewall")
    page = (await c.get("/")).text
    assert "provider&#x27;s firewall" in page and 'http-equiv="refresh"' not in page
    r = await c.post("/retry", data={"csrf": csrf_of(page)}, headers=post_headers())
    assert r.status_code == 303 and hits == [1]
    w.status = lambda: "FAILED: scan: disk read error"
    assert "Disk read error" in (await c.get("/")).text


async def test_downloads_are_session_only_and_withdrawn() -> None:
    w = WebWizard(port=PORT)
    link = w.offer("kit.pdf", b"%PDF-1.4 x", "application/pdf")
    assert (await client(w).get(link)).status_code == 401
    c = await signed_in(w)
    r = await c.get(link)
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert "attachment" in r.headers["content-disposition"]
    w.withdraw(link)
    assert (await c.get(link)).status_code == 404


async def test_done_page_after_finish() -> None:
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    await w.finish()
    assert "SelfMCP is ready" in (await c.get("/")).text


async def test_real_server_binds_loopback_only() -> None:
    w = WebWizard()
    await w.start()
    try:
        assert w.port > 0 and w._server.servers  # type: ignore[union-attr]
        socks = [s for srv in w._server.servers for s in srv.sockets]  # type: ignore[union-attr]
        assert all(s.getsockname()[0] == "127.0.0.1" for s in socks)
        async with httpx.AsyncClient() as c:
            r = await c.get(w.mint_url(), follow_redirects=False)
            assert r.status_code == 303
    finally:
        await w.finish()



async def test_done_page_shows_the_summary() -> None:
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    w.show_summary(["# SelfMCP install summary", "", "## Moved to your server", "",
                    "- 2 MCP server(s): fetch, <git>", "", "## Undo", "",
                    "- `selfmcp-install rollback-clients`: puts entries back"])
    page = (await c.get("/")).text
    assert "<h2>Moved to your server</h2>" in page and "&lt;git&gt;" in page
    assert "<code>selfmcp-install rollback-clients</code>" in page
    assert 'http-equiv="refresh"' not in page


async def test_referrer_policy_keeps_origin_on_form_posts() -> None:
    # "no-referrer" makes Safari and Chrome send "Origin: null" on a same-origin form POST,
    # which the Origin check refuses: every step of the real window failed (2026-12-06).
    w = WebWizard(port=PORT)
    c = await signed_in(w)
    r = await c.get("/")
    policy = r.headers["referrer-policy"]
    assert policy in {"same-origin", "strict-origin", "strict-origin-when-cross-origin"}

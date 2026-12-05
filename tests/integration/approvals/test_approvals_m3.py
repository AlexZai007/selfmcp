"""WS-Approve M3 against Postgres, the real outbox and Chromium (PLAN M3 acceptance:
``-m "m3 and approvals"``).

One running app (auth, devices, connectors, outbox, gateway, approvals on Postgres) and a
WebAuthn virtual authenticator: a send draft made by a tool call, a connector install, an
update proposal and a device registration are approved on ``/i/<id>`` by the page script
and ``navigator.credentials.get``. Also: pressing the button without a proof (what a
notify sink or a model with a browser can do) approves nothing, and cross-site POSTs to
``/i/*`` and ``/c/*`` are rejected. Skips without Postgres or Chromium.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import re
import socket
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pyotp
import pytest
from sqlalchemy import text

from selfmcp_core.testing.browser import passkey_page, require_browser
from selfmcp_core.testing.fakes import call_context, principal

pytestmark = [pytest.mark.m3, pytest.mark.approvals, pytest.mark.integration,
              pytest.mark.browser, pytest.mark.timeout(300)]

SERVER_TESTS = Path(__file__).resolve().parents[3] / "packages" / "server" / "tests"
WORDS = " ".join(["correct", "horse", "battery", "staple"])
DATA_RE = re.compile(r'<script type="application/json" id="d">(.*?)</script>', re.S)


def _load(name: str, path: Path) -> ModuleType:
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


@pytest.fixture(scope="module")
def gw() -> ModuleType:
    return _load("selfmcp_gateway_test_support", SERVER_TESTS / "gateway" / "support.py")


@pytest.fixture(scope="module")
def cs() -> ModuleType:
    return _load("selfmcp_connectors_test_support", SERVER_TESTS / "connectors" / "support.py")


@pytest.fixture(scope="module")
def upstream_url(gw: ModuleType) -> Iterator[str]:
    url, stop, _srv = gw.remote_fixture().serve_in_thread()
    try:
        yield url
    finally:
        stop()


class Rig:
    def __init__(self, base: str, ctx: Any) -> None:
        from selfmcp_server.auth import get_service
        from selfmcp_server.connectors import get_module as connectors_of
        from selfmcp_server.modules.approvals import get_module

        self.base, self.ctx = base, ctx
        self.mod, self.conn, self.auth = get_module(ctx), connectors_of(ctx), get_service(ctx)
        self.outbox = ctx.services.outbox
        self.owner: Any = None

    async def row(self, table: str, where: str, **params: Any) -> Any:
        async with self.ctx.engine.connect() as conn:
            return (await conn.execute(text(f"SELECT * FROM {table} WHERE {where}"),
                                       params)).mappings().first()

    async def draft(self, ns: str, marker: str) -> str:
        out = await self.ctx.services.dispatcher.dispatch(
            f"{ns}__send_message", {"to": "someone", "text": marker},
            call_context(principal()))
        assert out.status == "pending_confirmation"
        assert out.result.structured["approve_url"] == f"{self.base}/i/{out.draft_id}"
        return str(out.draft_id)

    async def status(self, draft_id: str) -> str:
        return str((await self.outbox.get(draft_id)).status)

    def totp(self) -> str:
        return pyotp.TOTP(self.auth.owner.totp_secret(self.owner)).now()


@asynccontextmanager
async def running(db_settings: Any, gw: ModuleType,
                  monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    import uvicorn

    from selfmcp_server.app import create_app
    from selfmcp_server.auth import AuthConfig
    from selfmcp_server.auth import make_register as auth_register
    from selfmcp_server.modules.approvals import get_module

    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    monkeypatch.setenv("SELFMCP_OUTBOX_ALLOW_CLI", "false")  # as in prod
    gw.write_dev_env(db_settings.data_dir, {})
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://localhost:{port}"  # a secure context for WebAuthn
    settings = db_settings.model_copy(update={"public_url": base})

    def catalog(ctx: Any) -> None:
        ctx.provide("catalog", gw.PgTestCatalog(lambda: ctx.engine))

    app = create_app(settings, modules=[
        catalog, "selfmcp_server.calllog",
        auth_register(config=AuthConfig(argon2_memory_kib=1024, argon2_time_cost=1,
                                        store="sql")),
        "selfmcp_server.devices", "selfmcp_server.connectors",
        "selfmcp_server.modules.outbox", "selfmcp_server.gateway",
        "selfmcp_server.modules.approvals"])
    ctx = app.state.ctx
    assert ctx.services.approvals is get_module(ctx).service  # the module fills the slot

    class Server(uvicorn.Server):  # same loop as the test: one engine, one loop
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    server = Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started or task.done():
                break
            await asyncio.sleep(0.05)
        assert server.started, "the app did not start"
        rig = Rig(base, ctx)
        # A fresh owner: one left behind by another test has a TOTP secret sealed with
        # that test's server key (or none at all), and this test types real codes.
        async with ctx.engine.begin() as conn:
            await conn.execute(text(
                "TRUNCATE approval, passkey, connection_network, token, auth_code, "
                "client_connection, oauth_client, owner CASCADE"))
        rig.owner, _uri = await rig.auth.owner.bootstrap("owner", WORDS)
        yield rig
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 20)


async def press(auth: Any, url: str, button: str = "#approve") -> str:
    await auth.page.goto(url)
    await auth.page.click(button)
    await auth.page.wait_for_selector("#result", timeout=20000)
    return str(await auth.page.inner_text("#result"))


async def test_owner_approves_with_a_passkey_and_nothing_else_does(
        db_settings: Any, gw: ModuleType, cs: ModuleType, upstream_url: str,
        monkeypatch: pytest.MonkeyPatch) -> None:
    await require_browser()
    fx = gw.remote_fixture()
    tag = uuid.uuid4().hex[:8]

    def sent(marker: str) -> int:
        return sum(m["text"] == marker for m in fx.SENT)

    async with running(db_settings, gw, monkeypatch) as r:
        ns = "a" + tag
        await r.ctx.services.upstreams.add_remote(ns, upstream_url, {},
                                                  effects={"read": gw.READ_TOOLS})
        async with passkey_page(r.base + "/healthz") as auth:
            # ---- register the passkey in the browser
            opts, state = await r.mod.passkeys.registration_options(r.owner.id, "owner")
            new = await r.mod.passkeys.verify_registration(await auth.create(opts), state)
            rec = await r.mod.passkeys.add(new, label="Virtual")
            assert (await r.row("passkey", "credential_id = :c",
                                c=rec.credential_id))["label"] == "Virtual"

            # ---- a draft made by a tool call: sent once, by the passkey
            m1 = uuid.uuid4().hex
            d1 = await r.draft(ns, m1)
            await auth.page.goto(f"{r.base}/i/{d1}")
            body = await auth.page.inner_text("#main")
            assert f"Send via {ns}" in body and m1 in body and sent(m1) == 0
            assert await press(auth, f"{r.base}/i/{d1}") == "Sent."
            assert sent(m1) == 1 and await r.status(d1) == "sent"
            row = await r.row("outbox", "id = :i", i=d1)
            assert row["approval_method"] == "passkey"
            used = await r.row("approval", "id = :i", i=row["approval_id"])
            assert used["action"] == "draft.approve" and used["target"] == d1
            assert used["used_at"] is not None and used["method"] == "passkey"
            assert bytes(used["credential_id"]) == rec.credential_id
            await auth.page.goto(f"{r.base}/i/{d1}")  # decided: nothing to approve again
            assert "Nothing is waiting" in await auth.page.inner_text("#result")
            assert sent(m1) == 1

            # ---- a touch without user verification approves nothing
            m2 = uuid.uuid4().hex
            d2 = await r.draft(ns, m2)
            await auth.set_user_verified(False)
            await auth.page.goto(f"{r.base}/i/{d2}")
            await auth.page.click("#approve")
            await auth.page.locator("#msg", has_text="passkey").wait_for(timeout=20000)
            assert await r.status(d2) == "pending" and sent(m2) == 0
            await auth.set_user_verified(True)

            # ---- "press the button": the page's own script context, its cookie and its
            # CSRF token, but no proof. This is all a notify sink, a link preview or a
            # model with a browser can do.
            await auth.page.goto(f"{r.base}/i/{d2}")
            pressed = await auth.page.evaluate(
                """async (extra) => {
                  const d = JSON.parse(document.getElementById('d').textContent);
                  const r = await fetch(location.pathname, {method: 'POST',
                    credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(Object.assign(
                      {challenge: d.challenge, csrf: d.csrf, decision: 'approve'}, extra))});
                  return r.status; }""", {})
            assert pressed == 400
            guessed = await auth.page.evaluate(
                """async () => {
                  const d = JSON.parse(document.getElementById('d').textContent);
                  const r = await fetch(location.pathname, {method: 'POST',
                    credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({challenge: d.challenge, csrf: d.csrf,
                      decision: 'approve', approved: true, method: 'passkey',
                      totp: '000000'})});
                  return r.status; }""")
            assert guessed == 403
            assert await r.status(d2) == "pending" and sent(m2) == 0

            # ---- cross-site: another origin's page posts to /i/* (and /c/*)
            page = DATA_RE.search(await auth.page.content())
            assert page is not None
            data = json.loads(page.group(1))
            cookies = {c["name"]: c["value"] for c in await auth.page.context.cookies()}
            evil = "https://evil.example.test"
            form = {"challenge": data["challenge"], "csrf": data["csrf"],
                    "decision": "approve", "totp": r.totp()}  # even with a valid code
            async with httpx.AsyncClient(base_url=r.base, cookies=cookies) as http:
                for headers in ({"Origin": evil, "Sec-Fetch-Site": "cross-site"},
                                {"Origin": r.base, "Sec-Fetch-Site": "cross-site"},
                                {"Origin": evil, "Sec-Fetch-Site": "same-origin"},
                                {}):
                    got = await http.post(f"/i/{d2}", data=form, headers=headers)
                    assert got.status_code == 403, headers
                got = await http.post("/i/login", json={}, headers={
                    "Origin": evil, "Sec-Fetch-Site": "cross-site"})
                assert got.status_code == 403
                for path in ("/c/anything/setup", "/c/anything/setup/login"):
                    got = await http.post(path, data={"x": "1"}, headers={
                        "Origin": evil, "Sec-Fetch-Site": "cross-site"})
                    assert got.status_code == 403, path
            # ... and a real browser on another origin (127.0.0.1 is not localhost)
            other = r.base.replace("localhost", "127.0.0.1")
            await auth.page.goto(other + "/healthz")
            await auth.page.evaluate(
                """async ([url, body]) => { try { await fetch(url, {method: 'POST',
                     mode: 'no-cors', credentials: 'include',
                     headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                     body: new URLSearchParams(body)}); } catch (e) {} }""",
                [f"{r.base}/i/{d2}", form])
            assert await r.status(d2) == "pending" and sent(m2) == 0

            # ---- reject needs the factor too, and sends nothing
            assert "Rejected" in await press(auth, f"{r.base}/i/{d2}", "#reject")
            assert await r.status(d2) == "rejected" and sent(m2) == 0

            # ---- connector install
            draft = (await r.conn.review.paste(f"https://mcp-{tag}.example.test/mcp",
                                               channel="owner"))[0]
            assert (await press(auth, f"{r.base}/i/{draft.id}")).startswith("Installed")
            assert (await r.conn.review.drafts.get(draft.id)).status == "approved"

            # ---- update proposal
            cid = "echo" + tag
            # a local-source manifest with no orchestrator in this stack: the runtime gate
            # (ADR 0095) is not what this test checks, the update approval is
            r.conn.registry.runtime_required = False
            await r.conn.registry.install(cs.manifest(cid), origin=cs.PASTE)
            prop = await r.conn.registry.propose_update(
                cid, to_digest="sha256:" + "b" * 64, manifest=cs.manifest(cid, title="Echo 2"))
            assert await press(auth, f"{r.base}/i/u_{prop.id}") == "Updated."
            assert (await r.conn.registry.connector(cid)).manifest_json["title"] == "Echo 2"
            assert (await r.row("approval", "target = :t", t=str(prop.id)))["action"] == \
                "connector.update"

            # ---- device registration
            name = f"Laptop {tag}"
            req = r.mod.requests.create("device.register", {"name": name, "kind": "computer"})
            assert name not in [d.name for d in await r.ctx.services.devices.list("owner")]
            assert await press(auth, f"{r.base}/i/{req.id}") == f"Registered {name}."
            assert name in [d.name for d in await r.ctx.services.devices.list("owner")]
            await auth.page.goto(f"{r.base}/i/{req.id}")  # single use
            assert "Nothing is waiting" in await auth.page.inner_text("#result")

            # ---- the authenticator code typed into the page's own form (no script)
            m3 = uuid.uuid4().hex
            d3 = await r.draft(ns, m3)
            await auth.page.goto(f"{r.base}/i/{d3}")
            await auth.page.click("summary")
            await auth.page.fill('input[name="totp"]', r.totp())
            await auth.page.click('button[name="decision"][value="approve"]')
            await auth.page.wait_for_selector("#result", timeout=20000)
            assert await auth.page.inner_text("#result") == "Sent."
            assert await r.status(d3) == "sent" and sent(m3) == 1

            # ---- every approval above was consumed exactly once
            async with r.ctx.engine.connect() as conn:
                rows = (await conn.execute(text(
                    "SELECT action, count(*) FROM approval WHERE used_at IS NOT NULL "
                    "GROUP BY action"))).all()
            assert dict(rows) == {"draft.approve": 3, "connector.install": 1,
                                  "connector.update": 1, "device.register": 1}

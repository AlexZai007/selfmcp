"""The real thing: Chromium with a WebAuthn virtual authenticator against a running app.
Approvals for a draft, a connector install, an update proposal and a device registration
go through the page script, ``navigator.credentials.get`` and py_webauthn (PLAN M3
acceptance). Skips without Chromium (``make playwright-install``).
"""

from __future__ import annotations

import asyncio
import importlib.util
import socket
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.testing.browser import passkey_page, require_browser

pytestmark = [pytest.mark.m3, pytest.mark.approvals, pytest.mark.browser,
              pytest.mark.timeout(180)]
WORDS = " ".join(["correct", "horse", "battery", "staple"])


class WallClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def _support() -> Any:
    name = "selfmcp_connectors_test_support"
    if name not in sys.modules:
        path = Path(__file__).parents[1] / "connectors" / "support.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


class Outbox:
    def __init__(self) -> None:
        self.drafts: dict[str, Any] = {}
        self.approvals: list[Any] = []

    def add(self, draft_id: str) -> Any:
        from datetime import timedelta

        from selfmcp_core.contracts.outbox import Draft

        now = datetime.now(UTC)
        d = self.drafts[draft_id] = Draft(
            id=draft_id, catalog_id=1, exposed_name="mail_send", status="pending",
            created_at=now, expires_at=now + timedelta(hours=1), title="Send via Work mail")
        return d

    async def get(self, draft_id: str) -> Any:
        return self.drafts.get(draft_id)

    async def preview(self, draft_id: str) -> dict[str, Any]:
        return {"to": "pat@example.test", "body": "see you at 5"}

    async def approve(self, draft_id: str, approval: Any) -> None:
        self.approvals.append(approval)
        self.drafts[draft_id].status = "sent" if approval.approve else "rejected"


@asynccontextmanager
async def running_app(tmp_path: Path) -> AsyncIterator[tuple[str, Any, Outbox]]:
    import uvicorn

    from selfmcp_core.settings import Settings
    from selfmcp_server.app import create_app
    from selfmcp_server.auth import AuthConfig
    from selfmcp_server.auth import make_register as auth_register
    from selfmcp_server.auth.store import MemoryAuthStore
    from selfmcp_server.modules.approvals import ApprovalsSettings, make_register

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://localhost:{port}"  # a secure context for WebAuthn
    outbox = Outbox()
    settings = Settings(env="test", use_fakes=True, log_json=False,
                        data_dir=tmp_path / "data", public_url=base)
    app = create_app(settings, services={"outbox": outbox}, modules=[
        auth_register(config=AuthConfig(argon2_memory_kib=1024, argon2_time_cost=1,
                                        store="memory"), store=MemoryAuthStore(),
                      clock=WallClock()),
        "selfmcp_server.devices", "selfmcp_server.connectors",
        make_register(settings=ApprovalsSettings(store="memory"))])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        yield base, app.state.ctx, outbox
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)


async def press(auth: Any, base: str, item_id: str, button: str = "#approve") -> str:
    await auth.page.goto(f"{base}/i/{item_id}")
    await auth.page.click(button)
    await auth.page.wait_for_selector("#result", timeout=15000)
    return str(await auth.page.inner_text("#result"))


async def test_approvals_with_a_virtual_authenticator(tmp_path: Path) -> None:
    await require_browser()
    from selfmcp_server.auth import get_service
    from selfmcp_server.connectors import get_module as connectors_of
    from selfmcp_server.modules.approvals import get_module

    async with running_app(tmp_path) as (base, ctx, outbox):
        mod, conn, s = get_module(ctx), connectors_of(ctx), _support()
        owner, _ = await get_service(ctx).owner.bootstrap("owner", WORDS)
        async with passkey_page(base + "/healthz") as auth:
            # ---- register the passkey in the browser
            opts, state = await mod.passkeys.registration_options(owner.id, "owner")
            new = await mod.passkeys.verify_registration(await auth.create(opts), state)
            await mod.passkeys.add(new, label="Virtual")
            assert len(await auth.credentials()) == 1

            # ---- sign in to the panel with it
            await auth.page.goto(f"{base}/i/login")
            await auth.page.click("#approve")
            await auth.page.wait_for_selector("#result", timeout=15000)
            assert await auth.page.inner_text("#result") == "Signed in."
            cookies = {c["name"]: c for c in await auth.page.context.cookies()}
            sess = await mod.sessions.get(cookies["selfmcp_panel"]["value"])
            assert sess is not None and sess.strong and cookies["selfmcp_panel"]["httpOnly"]

            # ---- a draft: the page script, the sensor, the outbox
            outbox.add("d_browser1")
            assert await press(auth, base, "d_browser1") == "Sent."
            assert outbox.approvals[0].method == "passkey"
            assert outbox.approvals[0].token.covers("draft.approve", "d_browser1")

            # ---- a touch without user verification approves nothing
            outbox.add("d_browser2")
            await auth.set_user_verified(False)
            await auth.page.goto(f"{base}/i/d_browser2")
            await auth.page.click("#approve")
            await auth.page.locator("#msg", has_text="passkey").wait_for(timeout=15000)
            assert "Nothing was approved" in await auth.page.inner_text("#msg")
            assert outbox.drafts["d_browser2"].status == "pending"
            await auth.set_user_verified(True)
            assert "Rejected" in await press(auth, base, "d_browser2", "#reject")
            assert outbox.drafts["d_browser2"].status == "rejected"

            # ---- connector install
            draft = (await conn.review.paste("https://mcp.example.test/mcp",
                                             channel="owner"))[0]
            assert (await press(auth, base, draft.id)).startswith("Installed")
            assert (await conn.review.drafts.get(draft.id)).status == "approved"

            # ---- update proposal
            await conn.registry.install(s.manifest("echo"), origin=s.PASTE)
            prop = await conn.registry.propose_update(
                "echo", to_digest="sha256:" + "b" * 64,
                manifest=s.manifest("echo", title="Echo 2"))
            assert await press(auth, base, f"u_{prop.id}") == "Updated."
            assert (await conn.registry.connector("echo")).manifest_json["title"] == "Echo 2"

            # ---- device registration
            req = mod.requests.create("device.register",
                                      {"name": "Work laptop", "kind": "computer"})
            assert await press(auth, base, req.id) == "Registered Work laptop."
            assert [d.name for d in await ctx.services.devices.list("owner")] == [
                "Work laptop"]

            # ---- a page from another origin cannot post the approval
            outbox.add("d_browser3")
            status = await auth.page.evaluate(
                """async (url) => { const r = await fetch(url, {method: 'POST',
                   headers: {'Content-Type': 'application/json'}, body: '{}'});
                   return r.status; }""", f"{base}/i/d_browser3")
            assert status == 403  # same origin, but no CSRF token of a page
            assert outbox.drafts["d_browser3"].status == "pending"


async def test_prf_output_from_a_virtual_authenticator(tmp_path: Path) -> None:
    await require_browser()
    from selfmcp_server.auth import get_service
    from selfmcp_server.modules.approvals import get_module

    async with running_app(tmp_path) as (base, ctx, _):
        mod = get_module(ctx)
        owner, _uri = await get_service(ctx).owner.bootstrap("owner", WORDS)
        async with passkey_page(base + "/healthz") as auth:
            await auth.cdp.send("WebAuthn.removeVirtualAuthenticator",
                                {"authenticatorId": auth.authenticator_id})
            added = await auth.cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
                "protocol": "ctap2", "ctap2Version": "ctap2_1", "transport": "internal",
                "hasResidentKey": True, "hasUserVerification": True, "isUserVerified": True,
                "hasPrf": True, "automaticPresenceSimulation": True}})
            auth.authenticator_id = added["authenticatorId"]
            opts, state = await mod.passkeys.registration_options(owner.id, "owner")
            new = await mod.passkeys.verify_registration(await auth.create(opts), state)
            assert new.prf_capable
            await mod.passkeys.add(new)
            outs = []
            for _ in range(2):
                opts, state = await mod.passkeys.login_options(owner.id, prf=True)
                got = await mod.passkeys.verify_login(await auth.get(opts), state)
                assert got.prf is not None and len(got.prf) == 32
                outs.append(got.prf)
            assert outs[0] == outs[1]  # same key + same salt = same unlock secret

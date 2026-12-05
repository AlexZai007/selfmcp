"""The panel in Chromium with a WebAuthn virtual authenticator: the page script, HTMX
under the strict CSP, and approvals of a draft, a connector install, an update proposal
and a device registration by a real passkey assertion checked with py_webauthn.
Skips without Chromium (``make playwright-install``)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts.approvals import (
    ApprovalAction,
    ApprovalProof,
    ApprovalTarget,
    ApprovalToken,
    Challenge,
    PasskeyProof,
)
from selfmcp_core.testing.browser import VirtualAuthenticator, passkey_page, require_browser
from selfmcp_core.testing.m3_fakes import FakeApprovals

from .conftest import PASSWORD, Env, make_env, seed

pytestmark = [pytest.mark.m3, pytest.mark.panel, pytest.mark.browser,
              pytest.mark.timeout(180)]
RP_ID = "localhost"


class WebAuthnApprovals(FakeApprovals):
    """``FakeApprovals`` whose passkey proof is a real WebAuthn assertion: py_webauthn
    checks origin, challenge, signature, counter and user verification; the bookkeeping
    (single use, expiry, failure count) stays the fake's."""

    origin = ""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.real: dict[str, tuple[bytes, int]] = {}  # credential id -> (public key, count)
        self._stand_in = next(iter(kw["passkeys"]))

    def register(self, credential: dict[str, Any], challenge: bytes) -> None:
        import webauthn
        from webauthn.helpers import bytes_to_base64url

        got = webauthn.verify_registration_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=self.origin, require_user_verification=True)
        self.real[bytes_to_base64url(got.credential_id)] = (got.credential_public_key,
                                                            got.sign_count)

    async def challenge(self, action: ApprovalAction,
                        target: ApprovalTarget | str) -> Challenge:
        import webauthn
        from webauthn.helpers import base64url_to_bytes, options_to_json
        from webauthn.helpers.structs import (
            PublicKeyCredentialDescriptor,
            UserVerificationRequirement,
        )

        ch = await super().challenge(action, target)
        opts = webauthn.generate_authentication_options(
            rp_id=RP_ID, challenge=ch.challenge,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c))
                               for c in self.real],
            user_verification=UserVerificationRequirement.REQUIRED)
        ch = replace(ch, public_key=json.loads(options_to_json(opts)))
        self.challenges[ch.id] = ch
        return ch

    async def verify(self, challenge_id: str, proof: ApprovalProof) -> ApprovalToken:
        import webauthn
        from webauthn.helpers.exceptions import InvalidAuthenticationResponse

        ch = self.challenges.get(challenge_id)
        if ch is None or not isinstance(proof, PasskeyProof):
            return await super().verify(challenge_id, proof)
        cid = str(proof.credential.get("id", ""))
        ok = False
        if cid in self.real:
            key, count = self.real[cid]
            try:
                got = webauthn.verify_authentication_response(
                    credential=dict(proof.credential), expected_challenge=ch.challenge,
                    expected_rp_id=RP_ID, expected_origin=self.origin,
                    credential_public_key=key, credential_current_sign_count=count,
                    require_user_verification=True)
                self.real[cid] = (key, got.new_sign_count)
                ok = True
            except InvalidAuthenticationResponse:
                ok = False
        # hand the fake its own kind of proof: a good one only when the real one was good
        return await super().verify(challenge_id, self._stand_in.sign(ch, uv=ok))


@asynccontextmanager
async def running_panel(tmp_path: Path) -> AsyncIterator[tuple[str, Env]]:
    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://localhost:{port}"  # a secure context for WebAuthn
    async with make_env(tmp_path, origin=base, approvals_cls=WebAuthnApprovals) as env:
        env.approvals.origin = base  # type: ignore[attr-defined]
        await seed(env)
        server = uvicorn.Server(uvicorn.Config(env.app, host="127.0.0.1", port=port,
                                               log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.05)
            assert server.started
            yield base, env
        finally:
            server.should_exit = True
            await asyncio.to_thread(thread.join, 10)


async def register_passkey(auth: VirtualAuthenticator, env: Env) -> None:
    import webauthn
    from webauthn.helpers import options_to_json
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    reg = webauthn.generate_registration_options(
        rp_id=RP_ID, rp_name="SelfMCP test", user_name="owner",
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED))
    created = await auth.create(json.loads(options_to_json(reg)))
    env.approvals.register(created, reg.challenge)  # type: ignore[attr-defined]


async def confirm_with_passkey(page: Any, flash: str) -> None:
    await page.wait_for_url("**/panel/confirm/ch_*")
    await page.click("#passkey-button")
    await page.wait_for_url(f"**m={flash}", timeout=15000)


async def shot(page: Any, name: str) -> None:
    """``SELFMCP_PANEL_SHOTS=<dir>`` keeps screenshots of the screens for a human to look at."""
    out = os.environ.get("SELFMCP_PANEL_SHOTS")
    if out:
        await page.screenshot(path=str(Path(out) / f"{name}.png"), full_page=True)


async def test_panel_in_a_browser_with_a_virtual_authenticator(tmp_path: Path) -> None:
    await require_browser()
    async with running_panel(tmp_path) as (base, env), \
            passkey_page(base + "/panel/login") as auth:
        page = auth.page
        problems: list[str] = []
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: problems.append(str(e)))
        await register_passkey(auth, env)

        # ---- sign in with the fallback factor, typed into the form
        await page.fill('input[name="password"]', PASSWORD)
        await page.fill('input[name="totp"]', env.totp)
        await page.click("main form button")
        await page.wait_for_url(base + "/panel/")
        # HTMX runs under the CSP and fills the Inbox badge
        await page.wait_for_selector("#inbox-badge .badge")
        assert await page.inner_text("#inbox-badge .badge") == "9"

        await shot(page, "home")

        # ---- a draft: nothing is sent until the sensor is touched
        await page.goto(base + "/panel/inbox")
        await shot(page, "inbox")
        await page.click('form[action="/panel/inbox/draft/d_qz1/approve"] button')
        await page.wait_for_url("**/panel/confirm/ch_*")
        assert env.outbox.drafts["d_qz1"].status == "pending"
        assert "mail_send" in await page.inner_text("main")
        await shot(page, "confirm")

        # touched without user verification: the browser refuses, nothing is approved
        await auth.set_user_verified(False)
        await page.click("#passkey-button")
        await page.wait_for_selector("#passkey-error:not([hidden])", timeout=15000)
        assert env.outbox.drafts["d_qz1"].status == "pending" and not env.outbox.decisions
        await auth.set_user_verified(True)
        await page.click("#passkey-button")
        await page.wait_for_url("**m=draft_approved", timeout=15000)
        assert env.outbox.drafts["d_qz1"].status == "approved"
        assert env.outbox.decisions[0][1].method == "passkey"
        assert await page.inner_text(".flash") == "Approved. It is being sent."

        # ---- an update proposal
        prop = env.seeded_update = (await env.mod.registry.store.updates(  # type: ignore[attr-defined]
            status="pending"))[0]
        await page.click(f'form[action="/panel/inbox/update/{prop.id}/approve"] button')
        await confirm_with_passkey(page, "update_approved")
        assert (await env.mod.registry.store.get_update(prop.id)).status == "approved"

        # ---- a notice goes away through HTMX, without a page load
        await page.click("#notice-n_qz1 form button")
        await page.wait_for_selector("#notice-n_qz1", state="detached")
        assert "/panel/inbox" in page.url

        # ---- a connector install: paste -> review -> install
        before = len(await env.mod.registry.instances())
        await page.goto(base + "/panel/mcp/add")
        await page.fill('textarea[name="text"]', "uvx qz-weather-mcp")  # not a browser MCP
        await page.click('form[action="/panel/connect/paste"] button.primary')
        await page.wait_for_url("**/panel/connect/review/d_*")
        await page.fill('input[name="namespace"]', "qzbrowser")
        await page.click('button[form="install-form"]')
        await page.wait_for_url("**/panel/confirm/ch_*")
        assert len(await env.mod.registry.instances()) == before
        await page.click("#passkey-button")
        await page.wait_for_url("**/panel/mcp/**", timeout=15000)
        assert "qzbrowser" in [i.ns for i in await env.mod.registry.instances()]

        # ---- a device registration
        await page.goto(base + "/panel/devices")
        await page.fill('form[action="/panel/devices/add"] input[name="name"]', "QzPhone")
        await page.click('form[action="/panel/devices/add"] button')
        await confirm_with_passkey(page, "device_added")
        assert "QzPhone" in [d.name for d in await env.devices.list("owner")]

        # ---- "are you sure" comes from the strings table and can be declined
        seen: list[str] = []

        async def decline(dialog: Any) -> None:
            seen.append(dialog.message)
            await dialog.dismiss()

        page.on("dialog", decline)
        await page.click("a.list-row")  # the device page has the one-click remove
        await page.click('form[action$="/revoke"] button')
        assert seen == ["Remove this device and disconnect its AI clients?"]
        assert all(not d.revoked for d in await env.devices.list("owner"))

        # ---- cancel on a confirm page changes nothing
        await page.goto(base + "/panel/advanced/connections")
        await page.click('form[action$="/revoke-all"] button')
        await page.wait_for_url("**/panel/confirm/ch_*")
        await page.click('form[action$="/cancel"] button')
        await page.wait_for_url("**m=cancelled")
        assert all(c.revoked_at is None for c in env.connections.rows.values())

        # ---- revoke-all takes the passkey only (ARCH 5.4): no code field on its page
        await page.click('form[action$="/revoke-all"] button')
        await page.wait_for_url("**/panel/confirm/ch_*")
        assert await page.locator('input[name="totp"]').count() == 0
        await page.click("#passkey-button")
        await page.wait_for_url("**m=connections_revoked**", timeout=15000)
        assert all(c.revoked_at is not None for c in env.connections.rows.values())
        assert await page.locator('form[action="/panel/vault/lock"]').count() == 1

        assert not problems, problems  # no CSP violation, no script error

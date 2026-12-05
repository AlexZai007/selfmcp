"""Which factor an action takes and what the confirm step shows (ARCH 5.4, 7.1; ADR 0047):
passkey-only actions, errors around the step, the review page that only reads, and
connector text that never becomes panel wording."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from selfmcp_core.contracts.approvals import ApprovalRateLimited
from selfmcp_core.testing.m3_fakes import FakeApprovals

from .conftest import Env, flash_of, make_env
from .test_strings import visible

pytestmark = [pytest.mark.m3, pytest.mark.panel, pytest.mark.approvals]


def passkey_only(full: Env) -> dict[str, dict[str, str]]:
    conn = full.seeded["connection"]  # type: ignore[attr-defined]
    base = f"/panel/advanced/connections/{conn.id}"
    return {"/panel/advanced/connections/revoke-all": {}, base + "/untaint": {},
            base + "/preset": {"preset": "full"}, "/panel/inbox/effects/qzsvc/accept": {}}


async def test_a_typed_code_is_not_enough_for_scopes_effects_and_revoke_all(full: Env) -> None:
    conn = full.seeded["connection"]  # type: ignore[attr-defined]
    full.clock.advance(timedelta(seconds=31))  # the sign-in code is spent
    for path, data in passkey_only(full).items():
        r = await full.post(path, data)
        loc = r.headers["location"]
        assert loc.startswith("/panel/confirm/"), path
        page = (await full.get(loc)).text
        assert "passkey-form" in page and 'name="totp"' not in page, path
        assert "A code from an authenticator app is not accepted here" in page
        got = await full.post(loc, {"totp": full.totp})  # a valid code, typed anyway
        assert got.status_code == 400 and "passkey-form" in got.text, path
    assert not full.approvals.consumed and not full.approvals.verified
    assert full.totp not in full.approvals.used_totp  # the code was not even spent
    assert full.connections.rows[conn.id].revoked_at is None
    assert full.connections.rows[conn.id].scopes == ("notes:read", "tools:read")
    assert await full.taint.tainted(conn.id) == "sensitive_output"
    # other actions still take the fallback code
    r = await full.post("/panel/devices/add", {"name": "QzPhone", "kind": "computer"})
    assert 'name="totp"' in (await full.get(r.headers["location"])).text
    assert flash_of(await full.approve(r, totp=True)) == "device_added"


async def test_passkey_only_action_without_a_passkey(tmp_path) -> None:
    async with make_env(tmp_path) as env:
        await env.sign_in()
        env.approvals.keys.clear()  # an owner who has only the authenticator app
        conn = env.connections.add("QzCodex")
        r = await env.post("/panel/advanced/connections/revoke-all")
        assert r.status_code == 409 and "can only be confirmed with a passkey" in r.text
        assert not env.panel.pending and env.connections.rows[conn.id].revoked_at is None
        # one connection can still be revoked: narrowing takes no factor
        assert flash_of(await env.post(
            f"/panel/advanced/connections/{conn.id}/revoke")) == "connection_revoked"


class TokenForAnotherMethod(FakeApprovals):
    """An approval service that would hand out a ``totp`` token for a passkey proof."""

    async def verify(self, challenge_id: str, proof: Any) -> Any:
        from dataclasses import replace

        return replace(await super().verify(challenge_id, proof), method="totp")


async def test_token_method_is_checked_after_verify(tmp_path) -> None:
    async with make_env(tmp_path, approvals_cls=TokenForAnotherMethod) as env:
        await env.sign_in()
        conn = env.connections.add("QzCodex")
        got = await env.approve(await env.post("/panel/advanced/connections/revoke-all"))
        assert got.status_code == 410 and env.connections.rows[conn.id].revoked_at is None


class Limited(FakeApprovals):
    limited = False

    async def challenge(self, action: Any, target: Any) -> Any:
        if self.limited:
            raise ApprovalRateLimited("slow down")
        return await super().challenge(action, target)


async def test_rate_limit_and_a_failing_action_are_pages_not_errors(tmp_path) -> None:
    async with make_env(tmp_path, approvals_cls=Limited) as env:
        await env.sign_in()
        env.outbox.add("d_qz1", "mail_send")
        conn = env.connections.add("QzCodex")
        await env.taint.mark(conn.id, "sensitive_output")
        env.approvals.limited = True
        r = await env.post("/panel/inbox/draft/d_qz1/approve")
        assert r.status_code == 429 and "Too many confirmation attempts" in r.text
        assert not env.panel.pending
        env.approvals.limited = False

        async def broken(_cid: Any) -> None:
            raise RuntimeError("QzBackendDown")

        env.taint.clear = broken  # type: ignore[method-assign]
        done = await env.approve(await env.post(
            f"/panel/advanced/connections/{conn.id}/untaint"))
        assert done.status_code == 303 and flash_of(done) == "action_failed"
        text = (await env.get(done.headers["location"])).text
        assert "the action failed" in text and "QzBackendDown" not in text
        assert await env.taint.tainted(conn.id) == "sensitive_output"

        # revoke-all goes on past a failing row and says how many it did
        other = env.connections.add("QzClaude")
        real = env.connections.revoke

        async def flaky(cid: Any) -> bool:
            if cid == conn.id:
                raise RuntimeError("QzBackendDown")
            return await real(cid)

        env.connections.revoke = flaky  # type: ignore[method-assign]
        done = await env.approve(await env.post("/panel/advanced/connections/revoke-all"))
        assert flash_of(done) == "connections_partly_revoked"
        assert "Only 1 AI clients were disconnected" in (await env.get(
            done.headers["location"])).text
        assert env.connections.rows[other.id].revoked_at is not None
        assert env.connections.rows[conn.id].revoked_at is None


async def test_confirm_page_shows_what_is_decided(full: Env) -> None:
    draft = full.seeded["draft"]  # type: ignore[attr-defined]
    r = await full.post(f"/panel/connect/review/{draft.id}/install",
                        {"namespace": "qznotes", "enable_hints": "1"})
    page = (await full.get(r.headers["location"])).text
    for token in ("Short name", "qznotes", "Use the labels the MCP declares",
                  "Turn on the MCP&#39;s tool hints", "Network access"):
        assert token in page, token
    assert "<span class=\"v\"><span data-v>no</span></span>" in page  # tool labels: not ticked
    assert "<span class=\"v\"><span data-v>yes</span></span>" in page  # hints: ticked
    # a draft: the content that will be sent, boxed as untrusted
    r = await full.post("/panel/inbox/draft/d_qz1/approve")
    page = (await full.get(r.headers["location"])).text
    assert '<pre class="untrusted" data-v>' in page and "QzHello" in page
    assert not [s for s in visible(page) if "Qz" in s]


class Prober:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def probe(self, hint: str) -> dict[str, Any]:
        self.seen.append(hint)
        return {"found": "QzProbed"}


async def test_review_page_only_reads_until_checks_are_asked_for(owner: Env) -> None:
    prober = Prober()
    owner.mod.review.prober = prober
    (draft,) = await owner.mod.review.paste("npx -y @qzacme/notes-mcp", channel="owner")
    draft.inference["review_probes"] = ["https://registry.example.org/qz"]
    await owner.mod.review.drafts.put(draft)
    page = f"/panel/connect/review/{draft.id}"
    for _ in range(2):
        text = (await owner.get(page)).text
        assert "Run checks" in text and "QzProbed" not in text
    assert not prober.seen and not (await owner.mod.review.drafts.get(draft.id)).probes
    # the install button does not probe either
    r = await owner.post(page + "/install", {})
    assert r.headers["location"].startswith("/panel/confirm/") and not prober.seen
    assert flash_of(await owner.post(page + "/check")) == "checks_done"
    assert prober.seen == ["https://registry.example.org/qz"]
    text = (await owner.get(page)).text
    assert "QzProbed" in text and "Run checks" not in text
    assert (await owner.post("/panel/connect/review/d_nope/check")).status_code == 404


async def test_review_marks_manifest_text_as_data(owner: Env) -> None:
    from selfmcp_server.connectors.review import Draft

    (draft,) = await owner.mod.review.paste("npx -y @qzacme/notes-mcp", channel="owner")
    assert isinstance(draft, Draft) and draft.manifest is not None
    page = f"/panel/connect/review/{draft.id}"
    assert "not stated" in (await owner.get(page)).text
    draft.manifest["publisher"] = {"name": "QzPublisher Ltd"}
    draft.manifest["effects"] = {"read": ["QzList"], "write": ["QzEdit"]}
    draft.inference["secrets"] = [{"slot": "QzSlot"}]
    await owner.mod.review.drafts.put(draft)
    text = (await owner.get(page)).text
    for token in ("<span data-v>QzPublisher Ltd</span>", "<code data-v>QzList</code>",
                  "<code data-v>QzSlot</code>", "Claimed by the package, not verified:"):
        assert token in text, token
    assert not [s for s in visible(text) if "Qz" in s]
    draft.manifest["publisher"] = {"name": "SelfMCP"}  # core wording is refused
    await owner.mod.review.drafts.put(draft)
    text = (await owner.get(page)).text
    assert "name refused" in text and "<span data-v>SelfMCP</span>" not in text


async def test_setup_error_keeps_connector_text_out_of_panel_wording(full: Env) -> None:
    login = full.seeded["login"]  # type: ignore[attr-defined]
    page = f"/panel/setup/{login.id}"
    await full.post(page, {"action": "start"})
    r = await full.post(page, {"action": "config"})  # the required secret is missing
    text = r.text if r.status_code != 303 else (await full.get(page)).text
    assert '<div class="untrusted" data-v>' in text
    alerts = [s for s in visible(text) if "api_secret" in s or "Missing" in s]
    assert not alerts, alerts  # what the driver said is marked data, not a panel sentence
    assert "Missing" in text or "api_secret" in text
    # a refusal by the setup driver: the panel's sentence and the driver's text apart
    r = await full.post(page, {"action": "step", "ans.phone": "+15551230000"})
    assert r.status_code == 409
    assert ('<p class="err" role="alert">Setup could not continue. The MCP reported:'
            '</p><div class="untrusted" data-v>setup is not waiting for step</div>') in r.text
    assert not [s for s in visible(r.text) if "not waiting" in s]

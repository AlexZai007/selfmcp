"""The approval step in front of dangerous panel actions (ARCH 7.1): only a passkey
assertion or a typed code for exactly that action lets it run."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from .conftest import ORIGIN, Env, csrf_of, flash_of

pytestmark = [pytest.mark.m3, pytest.mark.panel, pytest.mark.approvals]

APPROVE = "/panel/inbox/draft/d_qz1/approve"


def challenge_of(env: Env, r: httpx.Response):
    return env.approvals.challenges[r.headers["location"].rsplit("/", 1)[1]]


async def test_draft_approved_with_a_passkey(full: Env) -> None:
    r = await full.post(APPROVE)
    assert r.status_code == 303 and full.outbox.drafts["d_qz1"].status == "pending"
    page = await full.get(r.headers["location"])
    assert page.status_code == 200 and "passkey-form" in page.text
    assert "mail_send" in page.text and "d_qz1" in page.text
    ch = challenge_of(full, r)
    assert (ch.action, ch.target.id) == ("draft.approve", "d_qz1")
    done = await full.approve(r)
    assert flash_of(done) == "draft_approved"
    assert full.outbox.drafts["d_qz1"].status == "approved"
    (_, approval), = full.outbox.decisions
    assert approval.method == "passkey" and approval.token is not None
    assert ("consumed", "draft.approve", "d_qz1") in full.approvals.log
    # the passkey assertion made the session fresh
    assert (await full.sessions.get(full.client.cookies["__Host-selfmcp"])).fresh(
        full.clock.now())
    # the confirm page is gone and cannot be replayed
    assert (await full.get(r.headers["location"])).status_code == 410
    again = await full.post(r.headers["location"], {"credential": json.dumps(
        dict(full.passkey.sign(ch).credential))})
    assert again.status_code == 410 and len(full.outbox.decisions) == 1


async def test_draft_approved_with_a_typed_code(full: Env) -> None:
    full.clock.advance(timedelta(seconds=31))  # the sign-in code is spent
    done = await full.approve(await full.post(APPROVE), totp=True)
    assert flash_of(done) == "draft_approved"
    assert full.outbox.decisions[0][1].method == "totp"


async def test_pressing_buttons_approves_nothing(full: Env) -> None:
    """What a model driving a signed-in browser, or a notify-sink button, can do."""
    r = await full.post(APPROVE)
    loc = r.headers["location"]
    ch = challenge_of(full, r)
    tries = [
        {},  # just "press the button"
        {"credential": ""}, {"credential": "not json"}, {"credential": "[]"},
        {"credential": json.dumps({"id": full.passkey.credential_id, "response": {}})},
        {"credential": json.dumps(dict(full.passkey.sign(ch, uv=False).credential))},
        {"totp": "000000"},
    ]
    for data in tries:
        got = await full.post(loc, data)
        assert got.status_code in (400, 403), data
        assert "passkey-form" in got.text  # the page is shown again, nothing else
    assert full.outbox.drafts["d_qz1"].status == "pending" and not full.outbox.decisions
    # five wrong proofs lock the challenge: after that even the real passkey is too late
    for code in ("111111", "222222"):
        assert (await full.post(loc, {"totp": code})).status_code == 403
    done = await full.approve(r)
    assert done.status_code == 429 and "Too many confirmation attempts" in done.text
    assert full.outbox.drafts["d_qz1"].status == "pending" and not full.panel.pending


async def test_an_assertion_for_another_action_does_not_fit(full: Env) -> None:
    other = await full.post("/panel/devices/add", {"name": "QzPhone", "kind": "computer"})
    wrong = full.passkey.sign(challenge_of(full, other))
    r = await full.post(APPROVE)
    got = await full.post(r.headers["location"],
                          {"credential": json.dumps(dict(wrong.credential))})
    assert got.status_code == 403 and not full.outbox.decisions
    # and the device challenge cannot be finished through the draft's page either way round
    assert flash_of(await full.approve(other)) == "device_added"
    assert full.outbox.drafts["d_qz1"].status == "pending"


async def test_confirm_page_is_bound_to_the_session_that_asked(full: Env) -> None:
    r = await full.post(APPROVE)
    loc, ch = r.headers["location"], challenge_of(full, r)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=full.app),
                                 base_url=ORIGIN) as other:
        full.clock.advance(timedelta(seconds=31))
        token = csrf_of((await full.sign_in(other)).text)
        assert (await other.get(loc)).status_code == 410
        got = await other.post(loc, data={"csrf": token, "credential": json.dumps(
            dict(full.passkey.sign(ch).credential))},
            headers={"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"})
        assert got.status_code == 410
    assert not full.outbox.decisions


async def test_confirmation_expires_and_can_be_cancelled(full: Env) -> None:
    r = await full.post(APPROVE)
    full.clock.advance(timedelta(minutes=5, seconds=1))
    assert (await full.approve(r)).status_code == 410
    assert full.outbox.drafts["d_qz1"].status == "pending"

    r = await full.post(APPROVE)
    got = await full.post(r.headers["location"] + "/cancel")
    assert flash_of(got) == "cancelled" and got.headers["location"].startswith("/panel/inbox")
    assert (await full.approve(r)).status_code == 410
    assert not full.outbox.decisions and not full.panel.pending


async def test_outbox_refusal_is_reported(full: Env) -> None:
    r = await full.post(APPROVE)
    full.outbox.drafts["d_qz1"].status = "expired"  # raced with the expiry job
    assert flash_of(await full.approve(r)) == "draft_failed"
    assert flash_of(await full.post(APPROVE)) == "draft_gone"
    assert flash_of(await full.post("/panel/inbox/draft/d_none/approve")) == "draft_gone"


async def test_no_approval_service_means_no_dangerous_action(full: Env) -> None:
    full.deps.approvals = None
    r = await full.post(APPROVE)
    assert r.status_code == 503 and full.outbox.drafts["d_qz1"].status == "pending"


async def test_too_many_open_confirmations(full: Env) -> None:
    for _ in range(50):
        assert (await full.post(APPROVE)).status_code == 303
    assert (await full.post(APPROVE)).status_code == 429
    full.clock.advance(timedelta(minutes=6))  # expired ones are dropped
    assert (await full.post(APPROVE)).status_code == 303


async def test_what_needs_the_human_factor(full: Env) -> None:
    """Every widening or installing action stops at a confirm page; nothing ran."""
    s = full.seeded  # type: ignore[attr-defined]
    conn = s["connection"]
    cases = {
        APPROVE: ("draft.approve", {}),
        f"/panel/inbox/update/{s['update'].id}/approve": ("connector.update", {}),
        "/panel/inbox/effects/qzsvc/accept": ("connector.update", {}),
        f"/panel/connect/review/{s['draft'].id}/install": ("connector.install", {}),
        "/panel/connect/instance": ("connector.install",
                                    {"connector": "qzsvc", "namespace": "two"}),
        f"/panel/setup/{s['svc'].id}/notify": ("notify.enable",
                                               {"action": "enable", "accept": "1"}),
        "/panel/devices/add": ("device.register", {"name": "QzPhone", "kind": "computer"}),
        "/panel/advanced/connections/revoke-all": ("connections.revoke_all", {}),
        f"/panel/advanced/connections/{conn.id}/untaint": ("connection.widen", {}),
        f"/panel/advanced/connections/{conn.id}/preset": ("connection.widen",
                                                          {"preset": "full"}),
    }
    for path, (action, data) in cases.items():
        r = await full.post(path, data)
        assert r.status_code == 303 and r.headers["location"].startswith(
            "/panel/confirm/"), (path, r.headers.get("location"))
        assert challenge_of(full, r).action == action, path
    assert not full.approvals.consumed and not full.outbox.decisions
    assert len(await full.mod.registry.instances()) == 2
    assert len(await full.devices.list("owner")) == 1
    assert await full.taint.tainted(conn.id) == "sensitive_output"
    assert full.connections.rows[conn.id].revoked_at is None
    assert full.connections.rows[conn.id].scopes == ("notes:read", "tools:read")
    assert not [o for o in await full.mod.notify.options() if o["enabled"]]

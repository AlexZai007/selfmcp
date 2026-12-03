"""M3 fakes model the policy other workstreams build on (ADR 0040)."""

import dataclasses
import uuid
from datetime import timedelta

import pytest

from selfmcp_core import contracts as c
from selfmcp_core import ids
from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts import approvals as ap
from selfmcp_core.contracts import vault as v
from selfmcp_core.contracts.inbox import InboxItem
from selfmcp_core.scrub import Scrubber
from selfmcp_core.testing.fakes import (
    FakeApprovals,
    FakeAuthenticator,
    FakeInbox,
    FakePanelSessions,
    FakeServices,
    FakeTaint,
    FakeVault,
    fake_totp,
)
from selfmcp_core.vault_secrets import VaultSecrets

pytestmark = pytest.mark.m3
PW = "pw-" + "x" * 12  # built at run time; not a real credential


@pytest.fixture
def clock():
    return FrozenClock()


@pytest.fixture
def world(clock):
    """Owner passkey pinned in an unlocked vault and known to the approvals component."""
    key = FakeAuthenticator()
    vault = FakeVault.unlocked(password=PW, clock=clock)
    vault.state.passkeys[key.credential_id] = (key.public_key, key.label)
    vault.state.totp_secret = "totp-seed"
    approvals = FakeApprovals(clock=clock, passkeys=[key], totp_secret="totp-seed")
    return key, vault, approvals


def test_fakes_satisfy_protocols(world):
    _, vault, approvals = world
    svc: c.ApprovalService = approvals
    client: c.VaultClient = vault
    secrets = VaultSecrets(vault)
    resolver: c.SecretResolver = secrets
    sink: c.SecretSink = secrets
    inbox: c.Inbox = FakeInbox()
    taint: c.TaintTracker = FakeTaint()
    sessions: c.PanelSessions = FakePanelSessions()
    assert all([svc, client, resolver, sink, inbox, taint, sessions])
    assert FakeServices.build().vault.state.passkeys


# ---------------------------------------------------------------- approvals

async def test_passkey_approval_is_single_use_and_bound(world):
    key, _, approvals = world
    ch = await approvals.challenge("draft.approve", "d_1")
    assert ch.public_key["challenge"] == ap.b64url(ch.challenge)
    assert ch.public_key["userVerification"] == "required"
    token = await approvals.verify(ch.id, key.sign(ch))
    assert token.verified_by == "app" and token.proof is None
    with pytest.raises(ap.ApprovalUsed):
        await approvals.verify(ch.id, key.sign(ch))
    with pytest.raises(ap.ApprovalMismatch):
        await approvals.consume(token, "draft.approve", "d_2")
    with pytest.raises(ap.ApprovalMismatch):
        await approvals.consume(token, "connector.install", "d_1")
    await approvals.consume(token, "draft.approve", "d_1")
    with pytest.raises(ap.ApprovalUsed):
        await approvals.consume(token, "draft.approve", "d_1")


async def test_what_a_model_could_produce_never_approves(world, clock):
    key, _, approvals = world
    ch = await approvals.challenge("draft.approve", "d_1")
    stranger = FakeAuthenticator()
    other = await approvals.challenge("draft.approve", "d_2")
    for proof in (
        key.sign(ch, uv=False),                    # no user verification
        stranger.sign(ch),                         # unknown credential
        key.sign(other),                           # assertion for another draft
        ap.PasskeyProof({"id": key.credential_id, "response": {"clicked": True}}),
        ap.TotpProof("000000"),
    ):
        with pytest.raises(ap.ApprovalRejected):
            await approvals.verify(ch.id, proof)
    with pytest.raises(ap.ApprovalRateLimited):  # five failures lock the challenge
        await approvals.verify(ch.id, key.sign(ch))
    with pytest.raises(ap.ChallengeNotFound):
        await approvals.verify("ch_missing", key.sign(ch))
    late = await approvals.challenge("draft.approve", "d_3")
    clock.advance(ap.CHALLENGE_TTL)
    with pytest.raises(ap.ChallengeExpired):
        await approvals.verify(late.id, key.sign(late))


async def test_totp_fallback_and_token_expiry(world, clock):
    _, _, approvals = world
    ch = await approvals.challenge("device.register", "dev_1")
    code = fake_totp("totp-seed", clock.now())
    token = await approvals.verify(ch.id, ap.TotpProof(code))
    assert token.method == "totp"
    again = await approvals.challenge("device.register", "dev_2")
    with pytest.raises(ap.ApprovalRejected):  # a code works once
        await approvals.verify(again.id, ap.TotpProof(code))
    clock.advance(ap.TOKEN_TTL)
    with pytest.raises(ap.ChallengeExpired):
        await approvals.consume(token, "device.register", "dev_1")


# ---------------------------------------------------------------- vault: roles and reveal

async def test_worker_cannot_reveal_and_reveal_needs_the_human(world):
    key, vault, approvals = world
    planted = "planted-" + ids.new_id("pw")
    item = await vault.add_item("login", "personal", "Bank", {"password": planted})
    assert "password" in item.fields and planted not in repr(item)
    target = ap.ApprovalTarget(item.id, "password")
    token = await approvals.approve("vault.reveal", target, key)
    assert token.verified_by == "vaultd" and token.proof is not None

    with pytest.raises(v.VaultForbidden):
        await vault.as_role("worker").decrypt_for_reveal(item.id, "password", token)
    with pytest.raises(v.VaultForbidden):
        await vault.as_role("orchestrator").decrypt_for_reveal(item.id, "password", token)
    with pytest.raises(ap.ApprovalRejected):
        await vault.decrypt_for_reveal(item.id, "password", None)  # type: ignore[arg-type]

    other = await vault.add_item("login", "personal", "Mail", {"password": "other-" + planted})
    with pytest.raises(ap.ApprovalMismatch):
        await vault.decrypt_for_reveal(other.id, "password", token)
    # the app saying "approved" without the proof is not enough
    with pytest.raises(ap.ApprovalRejected):
        await vault.decrypt_for_reveal(item.id, "password",
                                       dataclasses.replace(token, proof=None))
    # a draft approval is not a reveal approval
    draft = await approvals.approve("draft.approve", item.id, key)
    with pytest.raises(ap.ApprovalRejected):
        await vault.decrypt_for_reveal(item.id, "password", draft)

    assert await vault.decrypt_for_reveal(item.id, "password", token) == planted
    with pytest.raises(ap.ApprovalUsed):
        await vault.decrypt_for_reveal(item.id, "password", token)
    assert vault.state.decrypts == [(item.id, "password")]


async def test_reveal_with_unpinned_passkey_fails(world, clock):
    _, vault, _ = world
    rogue = FakeAuthenticator()  # known to the app (e.g. a tampered passkey row), not pinned
    app = FakeApprovals(clock=clock, passkeys=[rogue])
    item = await vault.add_item("note", "personal", "Note", {"text": "planted-note-text"})
    token = await app.approve("vault.reveal", ap.ApprovalTarget(item.id, "text"), rogue)
    with pytest.raises(ap.ApprovalRejected):
        await vault.decrypt_for_reveal(item.id, "text", token)


async def test_pinning_needs_password_or_a_pinned_passkey(clock):
    vault = FakeVault(clock=clock)
    assert (await vault.status()).state == "uninitialized"
    assert await vault.init(PW)
    first, second = FakeAuthenticator(), FakeAuthenticator()
    with pytest.raises(v.VaultBadCredentials):
        await vault.passkey_pin(first.credential_id, first.public_key, 0, "Phone")
    assert await vault.passkey_pin(first.credential_id, first.public_key, 0, "Phone",
                                   password=PW) == 1
    app = FakeApprovals(clock=clock, passkeys=[first])
    token = await app.approve("passkey.add", second.credential_id, first)
    with pytest.raises(ap.ApprovalMismatch):
        await vault.passkey_pin("someone-else", second.public_key, 0, "Rogue", approval=token)
    assert await vault.passkey_pin(second.credential_id, second.public_key, 0, "Laptop",
                                   approval=token) == 2
    with pytest.raises(v.VaultForbidden):
        await vault.as_role("worker").passkey_list()


# ---------------------------------------------------------------- vault: lock clock

async def test_relock_on_inactivity_and_absolute_lifetime(world, clock):
    _, vault, _ = world
    await vault.set_policy(relock_after_s=3600, max_unlock_s=3 * 3600)
    item = await vault.add_item("note", "personal", "N", {"text": "planted-relock-text"})
    for _ in range(2):  # activity keeps it open
        clock.advance(timedelta(minutes=59))
        assert not (await vault.touch()).locked
    clock.advance(timedelta(minutes=61))
    st = await vault.status()
    assert st.state == "locked" and st.locked_reason == "inactivity"
    with pytest.raises(c.VaultLocked):
        await vault.add_item("note", "personal", "N2", {"text": "planted-relock-two"})
    assert [m.id for m in await vault.list_meta()] == [item.id]  # metadata stays readable

    with pytest.raises(v.VaultBadCredentials):
        await vault.unlock(password="wrong-" + PW)
    await vault.unlock(password=PW)
    for _ in range(4):  # touching every 50 min cannot outlive the absolute limit
        clock.advance(timedelta(minutes=50))
        st = await vault.touch()
    assert st.state == "locked" and st.locked_reason == "max_lifetime"


async def test_policy_bounds_and_lock_now(world):
    _, vault, _ = world
    for bad in (60, 91 * 86400):
        with pytest.raises(v.VaultInvalidParams):
            await vault.set_policy(relock_after_s=bad)
    st = await vault.lock("lost_device")
    assert st.locked and st.locked_reason == "lost_device"
    with pytest.raises(c.VaultLocked):
        await vault.set_policy(relock_after_s=7200)
    with pytest.raises(v.VaultForbidden):
        await vault.as_role("worker").lock("manual")


# ---------------------------------------------------------------- vault: connector slots

async def test_service_slots_work_while_locked_and_outputs_stay_fresh(world):
    _, vault, _ = world
    scrubber = Scrubber()
    secrets = VaultSecrets(vault, scrubber=scrubber)
    await vault.declare_slots("u_mail", ["app_password"], ["session"])
    owner_item = await vault.add_item("login", "personal", "Mail login",
                                      {"password": "planted-owner-password"})
    session = "planted-" + ids.new_id("session")

    with pytest.raises(c.SecretNotAllowed):  # undeclared slot
        await secrets.write_output("u_mail", "other", session)
    with pytest.raises(c.SecretNotAllowed):  # an owner item is never an output target
        await vault.bind_slot("u_mail", "session", owner_item.id)
    with pytest.raises(c.SecretNotAllowed):  # an output slot cannot be typed in
        await vault.set_slot("u_mail", "session", session)

    assert await secrets.write_output("u_mail", "session", session) == "session"
    await vault.set_slot("u_mail", "app_password", "planted-app-password")
    await secrets.write_output("u_mail", "session", session + "-v2")  # same fresh item
    service = await vault.list_meta(cls="service")
    assert len(service) == 2 and all(m.bound_upstreams == ("u_mail",) for m in service)
    assert {m.origin for m in service} == {"output:u_mail/session", "setup:u_mail/app_password"}
    with pytest.raises(c.SecretNotAllowed):  # core-created items are not hand-edited
        await vault.update_item(service[0].id, service[0].version, title="mine now")
    assert vault.state.items[owner_item.id].fields == {"password": "planted-owner-password"}

    await vault.lock("manual")
    assert secrets.locked is True and (await secrets.refresh()).locked
    orch = VaultSecrets(vault.as_role("orchestrator"), scrubber=scrubber)
    assert await orch.resolve("session", upstream_id="u_mail", slot="session") == session + "-v2"
    assert await orch.resolve_many({"session": "session", "app_password": "app_password"},
                                   upstream_id="u_mail") == {
        "session": session + "-v2", "app_password": "planted-app-password"}
    assert session not in scrubber.scrub(f"log line with {session}-v2")
    with pytest.raises(c.SecretNotAllowed):  # another instance cannot ask for it
        await orch.resolve("session", upstream_id="u_other", slot="session")
    with pytest.raises(v.VaultForbidden):
        await vault.as_role("orchestrator").write_output("u_mail", "session", "x" * 12)

    assert await secrets.unbind("u_mail") == 2
    assert await vault.list_meta(cls="service") == []
    assert all(i.trashed for i in vault.state.items.values() if i.core_created)  # trash, kept


async def test_personal_item_bound_to_a_slot_needs_unlock(world):
    _, vault, _ = world
    await vault.declare_slots("u_api", ["token"], [])
    item = await vault.add_item("api_key", "personal", "API", {"key": "planted-api-key-1"})
    with pytest.raises(v.VaultBadCredentials):  # a personal item: the owner decides
        await vault.bind_slot("u_api", "token", item.id)
    await vault.bind_slot("u_api", "token", item.id, password=PW)
    secrets = VaultSecrets(vault.as_role("worker"))
    assert await secrets.resolve(item.id, upstream_id="u_api", slot="token") == "planted-api-key-1"
    with pytest.raises(c.SecretNotAllowed):
        await secrets.resolve("v_someone_else", upstream_id="u_api", slot="token")
    await vault.lock()
    with pytest.raises(c.VaultLocked):
        await secrets.resolve(item.id, upstream_id="u_api", slot="token")
    assert secrets.locked is True
    vault.state.available = False
    with pytest.raises(c.VaultLocked):  # dead socket reads as locked for a call
        await secrets.resolve(item.id, upstream_id="u_api", slot="token")
    assert await secrets.refresh() is None
    await secrets.touch()  # never raises


async def test_seal_is_bound_to_purpose_and_aad(world):
    _, vault, _ = world
    worker = vault.as_role("worker")
    blob = await vault.seal("outbox", b"d_1", b"args")
    assert blob != b"args" and await worker.unseal("outbox", b"d_1", blob) == b"args"
    for purpose, aad in (("event", b"d_1"), ("outbox", b"d_2")):
        with pytest.raises(v.VaultError):
            await worker.unseal(purpose, aad, blob)
    with pytest.raises(v.VaultForbidden):
        await vault.as_role("orchestrator").unseal("outbox", b"d_1", blob)


# ---------------------------------------------------------------- inbox, taint, sessions

async def test_inbox_dedupe_and_compare_and_set(clock):
    inbox = FakeInbox(clock=clock)

    def q(key):
        return InboxItem(id=ids.inbox_question_id(), kind="question",
                         topic="upstream.question", status="pending",
                         created_at=clock.now(), upstream_id="u_1", dedupe_key=key)

    first = await inbox.add(q("call-1"))
    assert (await inbox.add(q("call-1"))).id == first.id
    await inbox.add(q("call-2"))
    assert await inbox.count_pending() == 2
    assert await inbox.resolve(first.id, "answered", via="inbox:panel")
    assert not await inbox.resolve(first.id, "declined", via="inbox:panel")
    assert (await inbox.get(first.id)).decided_via == "inbox:panel"
    assert len(await inbox.list()) == 1 and len(await inbox.list(status=None)) == 2
    assert (await inbox.add(q("call-1"))).id != first.id  # answered: a new question may come


async def test_taint_expires_and_never_shortens(clock):
    taint = FakeTaint(clock=clock, ttl=timedelta(hours=1))
    conn = uuid.uuid4()
    assert await taint.tainted(conn) is None
    await taint.mark(conn, "sensitive_output", until=clock.now() + timedelta(hours=3))
    await taint.mark(conn, "untrusted_content")
    clock.advance(timedelta(hours=2))
    assert await taint.tainted(conn) == "untrusted_content"
    clock.advance(timedelta(hours=2))
    assert await taint.tainted(conn) is None


async def test_panel_sessions(clock):
    sessions = FakePanelSessions(clock=clock)
    owner = uuid.uuid4()
    cookie, s = await sessions.create(owner, "password+totp")
    assert not s.strong and not s.fresh(clock.now()) and cookie not in repr(s)
    assert (await sessions.mark_fresh(cookie)).fresh(clock.now())
    strong_cookie, strong = await sessions.create(owner, "passkey")
    assert strong.strong and strong.fresh(clock.now())
    clock.advance(timedelta(minutes=6))
    assert not (await sessions.get(strong_cookie)).fresh(clock.now())
    assert await sessions.get("guess") is None
    assert await sessions.revoke_all(owner) == 2
    assert await sessions.get(cookie) is None
    cookie3, _ = await sessions.create(owner, "passkey")
    clock.advance(timedelta(hours=12))
    assert await sessions.get(cookie3) is None

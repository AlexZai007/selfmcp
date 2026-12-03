"""``FakeVault`` (what other workstreams test against) and the real daemon answer the same
policy questions the same way. One scenario, two implementations, equal transcripts."""

import dataclasses
import os
from datetime import timedelta

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.approvals import TOKEN_TTL, ApprovalTarget, ApprovalToken
from selfmcp_core.contracts.vault import bind_target, policy_target
from selfmcp_core.testing.m3_fakes import FakeAuthenticator, FakeVault
from selfmcp_vaultd.testing import SoftPasskey, make_engine, nonces, running_vaultd

pytestmark = [pytest.mark.m3, pytest.mark.vault]


def fake_approve(auth: FakeAuthenticator, clock, vault: FakeVault):
    def approve(action, target, issued=True, **kw):
        t, nonce, now = ApprovalTarget.of(target), os.urandom(32), clock.now()
        from selfmcp_core.contracts.approvals import challenge_digest

        if issued:  # what ``approval_challenge`` records
            vault.state.issued[nonce] = (action, t)

        return ApprovalToken(challenge_id="ch_" + os.urandom(6).hex(), action=action, target=t,
                             method="passkey", nonce=nonce, issued_at=now,
                             expires_at=now + TOKEN_TTL, verified_by="vaultd",
                             credential_id=auth.credential_id,
                             proof=auth.sign(challenge_digest(action, t, nonce), **kw))
    return approve


async def scenario(app, approve, key, clock, password) -> list:
    log: list = []

    async def step(name, coro):
        try:
            out = await coro
            log.append((name, "ok", out if isinstance(out, str | int | dict) else None))
        except Exception as e:
            log.append((name, getattr(e, "code", type(e).__name__)))

    worker, orch = app.as_role("worker"), app.as_role("orchestrator")
    await step("unlock before init", app.unlock(password=password))
    recovery = await app.init(password)
    await step("init twice", app.init(password))
    await step("first pin needs password", app.passkey_pin(*key))
    await step("pin", app.passkey_pin(*key, password=password))
    item = await app.add_item("login", "personal", "Bank", {"user": "u", "password": "p1"})
    svc = await app.add_item("token", "service", "Api", {"value": "t1"})
    t = ApprovalTarget(item.id, "password")
    await step("worker reveal", worker.decrypt_for_reveal(item.id, "password",
                                                          approve("vault.reveal", t)))
    await step("orchestrator add", orch.add_item("note", "personal", "n", {"a": "b"}))
    await step("worker lock", worker.lock())
    await step("reveal no proof", app.decrypt_for_reveal(
        item.id, "password", dataclasses.replace(approve("vault.reveal", t), proof=None)))
    await step("reveal no uv", app.decrypt_for_reveal(
        item.id, "password", approve("vault.reveal", t, uv=False)))
    await step("reveal other field token", app.decrypt_for_reveal(
        item.id, "password", approve("vault.reveal", ApprovalTarget(item.id, "user"))))
    await step("reveal over a nonce the app made up", app.decrypt_for_reveal(
        item.id, "password", approve("vault.reveal", t, issued=False)))
    nonce, _until = await app.approval_challenge("vault.reveal", t)
    log.append(("challenge", len(nonce)))
    await step("challenge for an unknown action", app.approval_challenge("nope", t))
    await step("worker challenge", worker.approval_challenge("vault.reveal", t))
    cid = key[0]
    await step("prf without proof", app.prf_enroll(cid, b"p" * 32))
    await step("prf by password", app.prf_enroll(cid, b"p" * 32, password=password))
    await step("unpin without proof", app.passkey_unpin(cid))
    await step("unpin bad password", app.passkey_unpin(cid, password=password + "x"))
    await step("totp_set without proof", app.totp_set("JBSWY3DPEHPK3PXP" * 2, "000000"))
    await step("policy off without password", app.set_policy(max_unlock_s=0))
    await step("policy shorter, no proof", app.set_policy(relock_after_s=86400))
    await step("policy longer, no proof", app.set_policy(relock_after_s=2 * 86400))
    await step("policy longer lifetime, no proof", app.set_policy(max_unlock_s=60 * 86400))
    await step("policy longer, approval for other values", app.set_policy(
        relock_after_s=2 * 86400,
        approval=approve("vault.policy", policy_target(3 * 86400, None))))
    await step("policy longer, other action", app.set_policy(
        relock_after_s=2 * 86400,
        approval=approve("vault.reveal", policy_target(2 * 86400, None))))
    await step("policy longer, bad password", app.set_policy(
        relock_after_s=2 * 86400, password=password + "x"))
    token = approve("vault.policy", policy_target(2 * 86400, None))
    await step("policy longer, approval", app.set_policy(relock_after_s=2 * 86400,
                                                         approval=token))
    await step("policy approval replay", app.set_policy(relock_after_s=3 * 86400,
                                                        approval=token))
    await step("policy longer, password", app.set_policy(relock_after_s=7 * 86400,
                                                         password=password))
    log.append(("policy", (await app.status()).relock_after_s))
    await step("policy too long", app.set_policy(max_unlock_s=10**12))
    await step("worker touch", worker.touch())
    token = approve("vault.reveal", t)
    await step("reveal", app.decrypt_for_reveal(item.id, "password", token))
    await step("reveal replay", app.decrypt_for_reveal(item.id, "password", token))
    await step("reveal missing field", app.decrypt_for_reveal(
        item.id, "nope", approve("vault.reveal", ApprovalTarget(item.id, "nope"))))
    await step("stale update", app.update_item(item.id, 9, title="x"))
    await step("policy too short", app.set_policy(relock_after_s=10))

    await app.declare_slots("up", ["in", "in2"], ["out"])
    await step("declare overlap", app.declare_slots("up2", ["a"], ["a"]))
    await step("bind owner item to output", app.bind_slot("up", "out", svc.id))
    await step("bind undeclared", app.bind_slot("up", "zzz", svc.id))
    await step("bind missing field", app.bind_slot("up", "in", svc.id, "nope"))
    await step("bind", app.bind_slot("up", "in", svc.id))
    await step("bind personal without proof", app.bind_slot("up", "in2", item.id, "password"))
    await step("bind personal, approval for another slot", app.bind_slot(
        "up", "in2", item.id, "password",
        approval=approve("vault.bind", bind_target("up", "in", item.id, "password"))))
    await step("resolve unbound personal", orch.resolve_slots("up", {"in2": "in2"}))
    await step("bind personal", app.bind_slot(
        "up", "in2", item.id, "password",
        approval=approve("vault.bind", bind_target("up", "in2", item.id, "password"))))
    await step("resolve personal", orch.resolve_slots("up", {"in2": "in2"}))
    await step("write_output to input", app.write_output("up", "in", "x"))
    await step("set_slot to output", app.set_slot("up", "out", "x"))
    await step("write_output", app.write_output("up", "out", "o1"))
    await step("write_output again", app.write_output("up", "out", "o2"))
    await step("resolve by slot", orch.resolve_slots("up", {"in": "in", "out": "out"}))
    await step("resolve by item", worker.resolve_slots("up", {"in": svc.id}))
    await step("resolve wrong ref", app.resolve_slots("up", {"in": item.id}))
    await step("resolve undeclared", app.resolve_slots("up", {"zzz": "zzz"}))
    await step("resolve other upstream", app.resolve_slots("other", {"in": "in"}))
    core = [m for m in await app.list_meta() if m.origin.startswith("output:")]
    await step("edit core item", app.update_item(core[0].id, core[0].version,
                                                 fields={"value": "mine"}))
    log.append(("items", sorted((m.cls, m.origin, m.fields) for m in await app.list_meta())))

    await app.lock("manual")
    await step("locked: add personal", app.add_item("note", "personal", "n", {"a": "b"}))
    await step("locked: resolve service", orch.resolve_slots("up", {"out": "out"}))
    await step("locked: resolve personal", orch.resolve_slots("up", {"in2": "in2"}))
    await step("locked: write_output", app.write_output("up", "out", "o3"))
    await step("locked: reveal", app.decrypt_for_reveal(
        item.id, "password", approve("vault.reveal", t)))
    await step("locked: set_policy", app.set_policy(relock_after_s=7200))
    await step("locked: seal", app.unseal("outbox", b"a", await worker.seal("outbox", b"a",
                                                                              b"data")))
    await step("bad password", app.unlock(password=password + "x"))
    st = await app.unlock(recovery_phrase=recovery)
    log.append(("unlocked by recovery", st.state))

    clock.advance(timedelta(days=6))
    await app.touch()
    clock.advance(timedelta(days=6))
    log.append(("after 12 d with a touch", (await app.status()).state))
    clock.advance(timedelta(days=7))
    st = await orch.status()
    log.append(("after 7 idle days", st.state, st.locked_reason))
    await app.unlock(password=password)
    for _ in range(31):
        clock.advance(timedelta(days=1))
        await app.touch()
    st = await app.status()
    log.append(("after 31 active days", st.state, st.locked_reason))
    log.append(("unbind", await app.unbind("up")))
    log.append(("left", sorted(m.title for m in await app.list_meta())))
    return log


class Roles:
    """Give the real client the fake's ``as_role``: one daemon, one socket per role."""

    def __init__(self, clients):
        self._clients = clients

    def as_role(self, role):
        return self._clients[role]

    def __getattr__(self, name):
        return getattr(self._clients["app"], name)


async def test_fake_and_real_vault_agree(password):
    start = FrozenClock()
    fake_clock, real_clock = FrozenClock(start.now()), FrozenClock(start.now())

    auth = FakeAuthenticator()
    fake = FakeVault(clock=fake_clock)
    fake.state.strict_nonces = True  # the real daemon always is
    fake_log = await scenario(fake, fake_approve(auth, fake_clock, fake),
                              (auth.credential_id, auth.public_key, 0, "k"), fake_clock,
                              password)

    eng = make_engine(clock=real_clock)
    pk = SoftPasskey(issuer=nonces(eng))
    async with running_vaultd(eng, role="app") as (app, _), \
            running_vaultd(eng, role="worker") as (worker, _), \
            running_vaultd(eng, role="orchestrator") as (orch, _):
        real = Roles({"app": app, "worker": worker, "orchestrator": orch})
        real_log = await scenario(
            real, lambda a, t, issued=True, **kw: pk.approve(
                a, t, clock=real_clock, nonce=None if issued else os.urandom(32), **kw),
            (pk.credential_id, pk.public_key, 0, "k"), real_clock, password)

    assert len(fake_log) == len(real_log) > 40
    for f, r in zip(fake_log, real_log, strict=True):
        assert f == r, (f, r)
    # ADR 0051: a longer timer needs the owner, a shorter one does not
    got = {e[0]: e[1] for e in real_log if e[0].startswith("policy")}
    assert got["policy shorter, no proof"] == "ok"
    for name in ("policy longer, no proof", "policy longer lifetime, no proof",
                 "policy longer, bad password"):
        assert got[name] == "bad_credentials", name
    assert got["policy longer, approval for other values"] not in ("ok", "bad_credentials")
    assert got["policy longer, other action"] not in ("ok", "bad_credentials")
    assert got["policy longer, approval"] == got["policy longer, password"] == "ok"
    assert got["policy approval replay"] not in ("ok", "bad_credentials")
    assert ("policy", 7 * 86400) in real_log

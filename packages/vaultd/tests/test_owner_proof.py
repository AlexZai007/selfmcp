"""What a compromised app cannot do on its own (ARCH §6.4): change the factors that prove
the owner, add a way to open the vault, hand a personal secret to a connector, or reuse and
stretch an approval. Each of these needs the vault password or an approval vaultd verifies
against the factors already pinned, over a nonce vaultd itself issued."""

import dataclasses
import os
from datetime import timedelta

import pyotp
import pytest

from selfmcp_core.contracts.approvals import (
    ApprovalMismatch,
    ApprovalRejected,
    ApprovalTarget,
    ApprovalUsed,
    ChallengeExpired,
    b64url,
)
from selfmcp_core.contracts.secrets import SecretNotAllowed
from selfmcp_core.contracts.vault import (
    RPC_METHODS,
    VaultBadCredentials,
    VaultInvalidParams,
    bind_target,
)
from selfmcp_vaultd.store import SlotRow
from selfmcp_vaultd.testing import SoftPasskey, make_engine, totp_token

from .conftest import app, pin, set_totp, soft, totp

pytestmark = [pytest.mark.m3, pytest.mark.vault]
UP = "up_evil"


@pytest.fixture
def secret_value() -> str:
    return "s3-" + os.urandom(8).hex()


@pytest.fixture
def item(unlocked, secret_value) -> str:
    return app(unlocked, "add_item", type="login", cls="personal", title="Bank",
               fields={"password": secret_value, "user": "owner"})["id"]


def reveal(engine, item, token):
    return app(engine, "decrypt_for_reveal", item=item, field="password",
               approval=token.to_wire())["value"]


def code_of(seed, clock) -> str:
    return pyotp.TOTP(seed).at(clock.now())


# ------------------------------------------------------------------ totp_set

def test_the_app_cannot_set_its_own_totp_secret(unlocked, passkey, item, clock, password,
                                                secret_value):
    seed = pyotp.random_base32()  # the attacker knows this one
    t = ApprovalTarget(item, "password")
    for how in ({}, {"password": password + "x"}):
        with pytest.raises(VaultBadCredentials):
            app(unlocked, "totp_set", secret=seed, code=code_of(seed, clock), **how)
    for bad in (totp(unlocked, code_of(seed, clock), "totp.set", "totp"),  # vouches for itself
                soft(unlocked).approve("totp.set", "totp", clock=clock)):
        with pytest.raises(ApprovalRejected):
            app(unlocked, "totp_set", secret=seed, code=code_of(seed, clock),
                approval=bad.to_wire())
    with pytest.raises(ApprovalMismatch):  # an approval for something else
        app(unlocked, "totp_set", secret=seed, code=code_of(seed, clock),
            approval=passkey.approve("vault.reveal", t, clock=clock).to_wire())
    assert unlocked.factors.totp_secret is None
    with pytest.raises(ApprovalRejected):  # so its "approvals" open nothing
        reveal(unlocked, item, totp(unlocked, code_of(seed, clock), "vault.reveal", t))
    assert not unlocked.audit_log
    assert RPC_METHODS["totp_set"].approval == "totp.set"


def test_totp_is_set_with_the_password_or_a_pinned_factor_and_a_code_of_the_new_secret(
        unlocked, passkey, item, clock, password, secret_value):
    first, second, third = (pyotp.random_base32() for _ in range(3))
    with pytest.raises(VaultInvalidParams):  # a typo in the secret must not lock the owner out
        app(unlocked, "totp_set", secret=first, code=code_of(second, clock), password=password)
    assert unlocked.factors.totp_secret is None
    assert app(unlocked, "status")["totp"] is False
    set_totp(unlocked, first, password=password)
    assert app(unlocked, "status")["totp"] is True  # the panel shows it (ADR 0095)
    ok = passkey.approve("totp.set", "totp", clock=clock)
    set_totp(unlocked, second, approval=ok.to_wire())  # replaced with a passkey approval
    with pytest.raises(ApprovalUsed):
        set_totp(unlocked, third, approval=ok.to_wire())
    clock.advance(timedelta(seconds=90))
    set_totp(unlocked, third, approval=totp(  # ... or with a code of the secret in place
        unlocked, code_of(second, clock), "totp.set", "totp").to_wire())
    clock.advance(timedelta(seconds=90))
    t = ApprovalTarget(item, "password")
    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, totp(unlocked, code_of(second, clock), "vault.reveal", t))
    assert reveal(unlocked, item,
                  totp(unlocked, code_of(third, clock), "vault.reveal", t)) == secret_value


# ------------------------------------------------------------------ PRF wraps, unpin

def test_prf_enrol_needs_the_password_or_that_passkeys_own_approval(unlocked, passkey,
                                                                    password, clock):
    other = soft(unlocked)
    pin(unlocked, other, password=password)
    cid, evil = passkey.credential_id, b64url(os.urandom(32))  # bytes the attacker chose
    for how in ({}, {"password": password + "x"}):
        with pytest.raises(VaultBadCredentials):
            app(unlocked, "prf_enroll", credential_id=cid, prf=evil, **how)
    for bad in (other.approve("passkey.prf", cid, clock=clock),  # another pinned key
                soft(unlocked).approve("passkey.prf", cid, clock=clock)):
        with pytest.raises(ApprovalRejected):
            app(unlocked, "prf_enroll", credential_id=cid, prf=evil, approval=bad.to_wire())
    with pytest.raises(ApprovalMismatch):
        app(unlocked, "prf_enroll", credential_id=cid, prf=evil, approval=passkey.approve(
            "passkey.prf", other.credential_id, clock=clock).to_wire())
    assert app(unlocked, "status")["prf_passkeys"] == 0
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultBadCredentials):  # no backdoor was left behind
        app(unlocked, "unlock", credential_id=cid, prf=evil)
    app(unlocked, "unlock", password=password)
    app(unlocked, "prf_enroll", credential_id=cid, prf=b64url(passkey.prf()),
        approval=passkey.approve("passkey.prf", cid, clock=clock).to_wire())
    app(unlocked, "lock", reason="manual")
    assert app(unlocked, "unlock", credential_id=cid,
               prf=b64url(passkey.prf()))["state"] == "unlocked"


def test_change_password_reports_and_can_drop_the_other_ways_in(unlocked, passkey, password):
    cid, prf = passkey.credential_id, b64url(passkey.prf())
    phrase = None
    app(unlocked, "prf_enroll", credential_id=cid, prf=prf, password=password)
    new = password + "-2"
    assert app(unlocked, "change_password", old=password, new=new) == {
        "prf_passkeys": 1, "recovery": True}  # told, not silently kept
    app(unlocked, "lock", reason="manual")
    assert app(unlocked, "unlock", credential_id=cid, prf=prf)["state"] == "unlocked"
    with pytest.raises(VaultInvalidParams):
        app(unlocked, "change_password", old=new, new=password, drop_wraps="yes")
    assert app(unlocked, "change_password", old=new, new=password, drop_wraps=True) == {
        "prf_passkeys": 0, "recovery": False}
    assert app(unlocked, "passkey_list")["passkeys"][0]["prf"] is False  # still pinned
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "unlock", credential_id=cid, prf=prf)
    assert phrase is None and unlocked.meta.wrapped_vk_recovery is None
    assert app(unlocked, "unlock", password=password)["state"] == "unlocked"


def test_unpinning_a_passkey_needs_the_owner(unlocked, passkey, password, clock):
    other = soft(unlocked)
    pin(unlocked, other, password=password)
    cid = passkey.credential_id
    for how in ({}, {"password": password + "x"}):
        with pytest.raises(VaultBadCredentials):
            app(unlocked, "passkey_unpin", credential_id=cid, **how)
    with pytest.raises(ApprovalRejected):
        app(unlocked, "passkey_unpin", credential_id=cid, approval=soft(unlocked).approve(
            "passkey.remove", cid, clock=clock).to_wire())
    with pytest.raises(ApprovalMismatch):
        app(unlocked, "passkey_unpin", credential_id=cid, approval=other.approve(
            "passkey.remove", other.credential_id, clock=clock).to_wire())
    assert app(unlocked, "status")["passkeys"] == 2
    assert app(unlocked, "passkey_unpin", credential_id=cid, approval=other.approve(
        "passkey.remove", cid, clock=clock).to_wire()) == {"pinned": 1}
    # a passkey may sign its own removal; the last one goes with the password too
    assert app(unlocked, "passkey_unpin", credential_id=other.credential_id,
               approval=other.approve("passkey.remove", other.credential_id,
                                      clock=clock).to_wire()) == {"pinned": 0}


# ------------------------------------------------------------------ slot binding

def test_binding_a_personal_item_to_a_connector_needs_the_owner(unlocked, passkey, item,
                                                                password, clock, secret_value):
    """PoC of the review: declare a slot for an instance the attacker controls, bind the
    bank password to it, read it back as the orchestrator. Stops at the bind."""
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["tok", "tok2"], outputs=[])
    for how in ({}, {"password": password + "x"}):
        with pytest.raises(VaultBadCredentials):
            app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=item,
                field="password", **how)
    wrong = (bind_target(UP, "tok", item, "user"), bind_target(UP, "tok2", item, "password"),
             bind_target("up_mail", "tok", item, "password"))
    for target in wrong:  # approved for another field, slot or instance
        with pytest.raises(ApprovalMismatch):
            app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=item, field="password",
                approval=passkey.approve("vault.bind", target, clock=clock).to_wire())
    with pytest.raises(ApprovalMismatch):  # a reveal approval is not a bind approval
        app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=item, field="password",
            approval=passkey.approve("vault.reveal", ApprovalTarget(item, "password"),
                                     clock=clock).to_wire())
    for role in ("app", "worker", "orchestrator"):
        with pytest.raises(Exception) as e:
            unlocked.handle(role, "resolve_slots", {"upstream_id": UP, "refs": {"tok": "tok"}})
        assert e.value.code == "secret_not_found"
    assert not unlocked.audit_log and unlocked.store.get_item(item).bound_upstreams == ()

    ok = passkey.approve("vault.bind", bind_target(UP, "tok", item, "password"), clock=clock)
    app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=item, field="password",
        approval=ok.to_wire())
    assert unlocked.handle("orchestrator", "resolve_slots", {
        "upstream_id": UP, "refs": {"tok": "tok"}})["values"] == {"tok": secret_value}
    # the same live binding again is a no-op; a service item needs no approval at all
    app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=item, field="password")
    svc = app(unlocked, "add_item", type="token", cls="service", title="Api",
              fields={"value": "t-" + os.urandom(4).hex()})["id"]
    app(unlocked, "bind_slot", upstream_id=UP, slot="tok2", item=svc)
    # the owner's own change of mind: unbinding and binding again asks again
    app(unlocked, "unbind", upstream_id=UP)
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["tok"], outputs=[])
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=item, field="password")
    with pytest.raises(ApprovalUsed):  # one approval, one binding
        app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=item, field="password",
            approval=ok.to_wire())


def test_a_slot_row_written_behind_vaultd_authorizes_nothing(unlocked, store, item, password,
                                                             secret_value):
    """The rows of ``vault_slot`` and ``bound_upstreams`` are plain. Whoever can write them
    (the app's database user, a restored dump) still cannot make a binding: the binding
    that counts is inside the item's ciphertext."""
    svc_secret = "t-" + os.urandom(6).hex()
    svc = app(unlocked, "add_item", type="token", cls="service", title="Api",
              fields={"value": svc_secret})["id"]
    for target, field in ((item, "password"), (svc, "value")):
        store.put_slot(SlotRow(UP, "tok", "input", target, field))
        row = store.get_item(target)
        store.update_item(dataclasses.replace(row, bound_upstreams=(UP,)), row.version)
        for role in ("app", "worker", "orchestrator"):
            with pytest.raises(SecretNotAllowed):
                unlocked.handle(role, "resolve_slots", {
                    "upstream_id": UP, "refs": {"tok": "tok"}})
    assert not unlocked.audit_log
    # a binding the owner made for one instance, copied to another instance or slot
    app(unlocked, "declare_slots", upstream_id="up_mail", inputs=["pw"], outputs=[])
    app(unlocked, "bind_slot", upstream_id="up_mail", slot="pw", item=item, field="password",
        password=password)
    for forged in (SlotRow(UP, "tok", "input", item, "password"),
                   SlotRow("up_mail", "other", "input", item, "password"),
                   SlotRow("up_mail", "pw", "input", item, "user")):
        store.put_slot(forged)
        with pytest.raises(SecretNotAllowed):
            unlocked.handle("orchestrator", "resolve_slots", {
                "upstream_id": forged.upstream_id, "refs": {forged.slot: forged.slot}})
    store.put_slot(SlotRow("up_mail", "pw", "input", item, "password"))
    assert unlocked.handle("orchestrator", "resolve_slots", {
        "upstream_id": "up_mail", "refs": {"pw": "pw"}})["values"] == {"pw": secret_value}
    # the fresh-item rule still holds: a core-created value is not lent to another instance
    app(unlocked, "set_slot", upstream_id="up_mail", slot="pw", value="core")
    core = next(r for r in store.list_items() if r.core_created)
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["tok"], outputs=[])
    store.update_item(dataclasses.replace(core, bound_upstreams=("up_mail", UP)), core.version)
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "bind_slot", upstream_id=UP, slot="tok", item=core.id)


# ------------------------------------------------------------------ approval lifetime

def test_only_nonces_vaultd_issued_are_accepted(unlocked, passkey, item, clock, password):
    t = ApprovalTarget(item, "password")
    homemade = SoftPasskey(credential_id=passkey.credential_id, _key=passkey._key)
    with pytest.raises(ApprovalRejected):  # the right key over a nonce the app made up
        reveal(unlocked, item, homemade.approve("vault.reveal", t, clock=clock))
    seed = pyotp.random_base32()
    set_totp(unlocked, seed, password=password)
    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, totp_token(code_of(seed, clock), "vault.reveal", t, clock=clock))
    # a nonce issued for one action or target does not serve another
    n = unlocked.handle("app", "approval_challenge", {
        "action": "vault.reveal", "target": {"id": item, "field": "user"}})
    assert n["expires_at"] == (clock.now() + timedelta(minutes=6)).isoformat()
    from selfmcp_core.contracts.approvals import b64url_decode

    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, homemade.approve("vault.reveal", t, clock=clock,
                                                nonce=b64url_decode(n["nonce"])))
    assert not unlocked.audit_log
    for bad in ({"action": "nope", "target": {"id": item}}, {"action": "vault.reveal",
                                                             "target": "x"},
                {"action": "vault.reveal", "target": {}}):
        with pytest.raises(VaultInvalidParams):
            unlocked.handle("app", "approval_challenge", bad)
    for role in ("worker", "orchestrator"):
        with pytest.raises(Exception) as e:
            unlocked.handle(role, "approval_challenge", {"action": "vault.reveal",
                                                         "target": {"id": item}})
        assert e.value.code == "forbidden_role"


def test_an_old_assertion_with_rewritten_times_is_refused(unlocked, passkey, item, clock,
                                                         store, server_key, password):
    """The times in a token come from the app. The deadline that counts is the one vaultd
    set when it issued the nonce (6 min), and a used or forgotten nonce never comes back."""
    t = ApprovalTarget(item, "password")
    old = passkey.approve("vault.reveal", t, clock=clock)
    clock.advance(timedelta(hours=5))
    fresh_times = dataclasses.replace(old, issued_at=clock.now(),
                                      expires_at=clock.now() + timedelta(seconds=60),
                                      challenge_id="ch_" + os.urandom(6).hex())
    with pytest.raises(ChallengeExpired):
        reveal(unlocked, item, fresh_times)
    with pytest.raises(ApprovalRejected):  # and it is forgotten for good
        reveal(unlocked, item, fresh_times)
    # single use does not rest on the list of burned digests
    used = passkey.approve("vault.reveal", t, clock=clock)
    reveal(unlocked, item, used)
    unlocked.factors.used.clear()
    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, used)
    # an approval in flight does not survive a restart of the daemon
    pending = passkey.approve("vault.reveal", t, clock=clock)
    again = make_engine(store=store, clock=clock, server_key=server_key)
    app(again, "unlock", password=password)
    with pytest.raises(ApprovalRejected):
        reveal(again, item, pending)
    assert len(unlocked.audit_log) == 1 and not again.audit_log


def test_pending_challenges_are_bounded(unlocked, item):
    from selfmcp_vaultd.factors import MAX_PENDING

    for _ in range(MAX_PENDING + 50):
        unlocked.handle("app", "approval_challenge", {"action": "vault.reveal",
                                                      "target": {"id": item}})
    assert len(unlocked.verifier._pending) == MAX_PENDING

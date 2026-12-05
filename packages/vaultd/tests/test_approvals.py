"""Approval tokens are verified by vaultd itself against the keys it pinned (ARCH §6.4):
reveal without a valid assertion fails, whatever the app says."""

import dataclasses
import os
from datetime import timedelta

import pyotp
import pytest

from selfmcp_core.contracts.approvals import (
    ApprovalMismatch,
    ApprovalRateLimited,
    ApprovalRejected,
    ApprovalTarget,
    ApprovalUsed,
    ChallengeExpired,
    b64url,
)
from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound, VaultLocked
from selfmcp_core.testing.m3_fakes import FakeAuthenticator
from selfmcp_vaultd.factors import RelyingParty
from selfmcp_vaultd.testing import SoftPasskey, make_engine, nonces

from .conftest import app, pin, set_totp, soft, totp

pytestmark = [pytest.mark.m3, pytest.mark.vault]


@pytest.fixture
def secret_value() -> str:
    return "s3-" + os.urandom(8).hex()


@pytest.fixture
def item(unlocked, secret_value) -> str:
    return app(unlocked, "add_item", type="login", cls="personal", title="Bank",
               fields={"password": secret_value, "user": "owner"})["id"]


def reveal(engine, item, field, token):
    wire = token if token is None or isinstance(token, dict) else token.to_wire()
    return app(engine, "decrypt_for_reveal", item=item, field=field, approval=wire)["value"]


def test_reveal_with_a_valid_assertion(unlocked, passkey, item, secret_value):
    token = passkey.approve("vault.reveal", ApprovalTarget(item, "password"),
                            clock=unlocked.clock)
    assert reveal(unlocked, item, "password", token) == secret_value
    assert unlocked.audit_log[-1] == {"method": "decrypt_for_reveal", "role": "app",
                                      "item": item, "field": "password"}
    assert secret_value not in repr(list(unlocked.audit_log))
    with pytest.raises(ApprovalUsed):  # single use
        reveal(unlocked, item, "password", token)


def test_reveal_without_a_valid_assertion_fails(unlocked, passkey, item, clock):
    unlocked.handle("app", "set_policy", {"reveal_open": False})  # the per-value gate on
    t = ApprovalTarget(item, "password")
    good = passkey.approve("vault.reveal", t, clock=clock)
    stranger, fake = soft(unlocked), FakeAuthenticator()
    no_proof = dataclasses.replace(good, proof=None)  # "the app says it was approved"
    cases = {
        "no approval": None,
        "not a token": {"approved": True},
        "token without the proof": no_proof.to_wire(),
        "unpinned passkey": stranger.approve("vault.reveal", t, clock=clock),
        "no user verification": passkey.approve("vault.reveal", t, clock=clock, uv=False),
        "another origin": passkey.approve("vault.reveal", t, clock=clock,
                                          origin="https://evil.test"),
        "fake authenticator format": dataclasses.replace(good, proof=fake.sign(os.urandom(32))),
        "nonce swapped after signing": dataclasses.replace(good, nonce=os.urandom(32)),
    }
    for name, token in cases.items():
        with pytest.raises(ApprovalRejected):
            reveal(unlocked, item, "password", token)
        assert not unlocked.audit_log, name
    # an assertion for something else never opens this field
    for other in (passkey.approve("vault.reveal", ApprovalTarget(item, "user"), clock=clock),
                  passkey.approve("vault.reveal", ApprovalTarget("v_other", "password"),
                                  clock=clock),
                  passkey.approve("vault.totp", ApprovalTarget(item), clock=clock),
                  passkey.approve("draft.approve", ApprovalTarget(item, "password"),
                                  clock=clock)):
        with pytest.raises(ApprovalMismatch):
            reveal(unlocked, item, "password", other)
    # relabelling a signed token for another target breaks the signature
    relabelled = dataclasses.replace(
        passkey.approve("vault.reveal", ApprovalTarget(item, "user"), clock=clock), target=t)
    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, "password", relabelled)
    assert not unlocked.audit_log


def test_expired_and_future_tokens(unlocked, passkey, item, clock):
    t = ApprovalTarget(item, "password")
    token = passkey.approve("vault.reveal", t, clock=clock)
    clock.advance(timedelta(seconds=60))
    with pytest.raises(ChallengeExpired):
        reveal(unlocked, item, "password", token)
    long_lived = dataclasses.replace(passkey.approve("vault.reveal", t, clock=clock),
                                     expires_at=clock.now() + timedelta(days=1))
    with pytest.raises(ChallengeExpired):  # the app cannot stretch a token
        reveal(unlocked, item, "password", long_lived)


def test_replay_is_refused_even_under_a_new_challenge_id_and_after_restart(
        unlocked, passkey, item, clock, store, server_key, password):
    token = passkey.approve("vault.reveal", ApprovalTarget(item, "password"), clock=clock)
    reveal(unlocked, item, "password", token)
    replay = dataclasses.replace(token, challenge_id="ch_" + os.urandom(6).hex())
    with pytest.raises(ApprovalUsed):
        reveal(unlocked, item, "password", replay)
    again = make_engine(store=store, clock=clock, server_key=server_key)
    app(again, "unlock", password=password)
    with pytest.raises(ApprovalUsed):
        reveal(again, item, "password", replay)


def test_signature_counter_must_grow(unlocked, password, item, clock):
    pk = soft(unlocked)
    pin(unlocked, pk, password=password)
    t = ApprovalTarget(item, "password")
    reveal(unlocked, item, "password", pk.approve("vault.reveal", t, clock=clock))
    pk.sign_count -= 2  # a cloned authenticator that is behind
    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, "password", pk.approve("vault.reveal", t, clock=clock))


def test_five_bad_proofs_lock_a_challenge(unlocked, passkey, item, clock):
    t = ApprovalTarget(item, "password")
    bad = dataclasses.replace(passkey.approve("vault.reveal", t, clock=clock, uv=False))
    for _ in range(5):
        with pytest.raises(ApprovalRejected):
            reveal(unlocked, item, "password", bad)
    with pytest.raises(ApprovalRateLimited):
        reveal(unlocked, item, "password", bad)


def test_reveal_needs_the_vault_unlocked_and_an_existing_field(unlocked, passkey, item, clock):
    token = passkey.approve("vault.reveal", ApprovalTarget(item, "nope"), clock=clock)
    with pytest.raises(SecretNotFound):
        reveal(unlocked, item, "nope", token)
    app(unlocked, "lock", reason="manual")
    token = passkey.approve("vault.reveal", ApprovalTarget(item, "password"), clock=clock)
    with pytest.raises(VaultLocked):
        reveal(unlocked, item, "password", token)


def test_totp_fallback_is_verified_inside_vaultd(unlocked, item, clock, secret_value,
                                                 password):
    t = ApprovalTarget(item, "password")
    with pytest.raises(ApprovalRejected):  # no TOTP secret set yet
        reveal(unlocked, item, "password", totp(unlocked, "123456", "vault.reveal", t))
    seed = pyotp.random_base32()
    set_totp(unlocked, seed, password=password)
    code = pyotp.TOTP(seed).at(clock.now())
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, "password", totp(unlocked, wrong, "vault.reveal", t))
    assert reveal(unlocked, item, "password",
                  totp(unlocked, code, "vault.reveal", t)) == secret_value
    with pytest.raises(ApprovalRejected):  # the same code never works twice
        reveal(unlocked, item, "password", totp(unlocked, code, "vault.reveal", t))
    clock.advance(timedelta(minutes=5))
    with pytest.raises(ApprovalRejected):  # and not once it is old
        reveal(unlocked, item, "password", totp(unlocked, code, "vault.reveal", t))


def test_totp_code_of_an_item_needs_its_own_approval(unlocked, passkey, clock):
    seed = pyotp.random_base32()
    tid = app(unlocked, "add_item", type="totp", cls="personal", title="Shop 2FA",
              fields={"seed": seed})["id"]
    with pytest.raises(ApprovalMismatch):
        app(unlocked, "totp_code", item=tid, approval=passkey.approve(
            "vault.reveal", ApprovalTarget(tid, "seed"), clock=clock).to_wire())
    out = app(unlocked, "totp_code", item=tid, approval=passkey.approve(
        "vault.totp", ApprovalTarget(tid), clock=clock).to_wire())
    assert out["code"] == pyotp.TOTP(seed).at(clock.now()) and out["valid_until"]
    uri = pyotp.TOTP(seed).provisioning_uri(name="me", issuer_name="Shop")
    assert app(unlocked, "add_item", type="totp", cls="personal", title="via uri",
               fields={"seed": uri})["id"]


def test_the_hubs_own_second_factor_is_never_stored_as_an_item(unlocked, password):
    own = pyotp.random_base32()
    set_totp(unlocked, own, password=password)
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "add_item", type="totp", cls="personal", title="x", fields={"seed": own})
    uri = pyotp.TOTP(pyotp.random_base32()).provisioning_uri(
        name="owner", issuer_name="SelfMCP hub.test")
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "add_item", type="totp", cls="personal", title="x", fields={"seed": uri})


def test_adding_a_passkey_needs_password_or_a_pinned_passkey(unlocked, passkey, password,
                                                             clock):
    new, rogue = soft(unlocked), soft(unlocked)
    with pytest.raises(ApprovalRejected):
        pin(unlocked, new)
    with pytest.raises(ApprovalRejected):  # the new key cannot vouch for itself
        pin(unlocked, new, approval=new.approve(
            "passkey.add", new.credential_id, clock=clock).to_wire())
    with pytest.raises(ApprovalMismatch):  # an approval for one key does not pin another
        pin(unlocked, rogue, approval=passkey.approve(
            "passkey.add", new.credential_id, clock=clock).to_wire())
    ok = passkey.approve("passkey.add", new.credential_id, clock=clock)
    assert pin(unlocked, new, approval=ok.to_wire()) == {"pinned": 2}
    with pytest.raises(ApprovalUsed):
        pin(unlocked, new, approval=ok.to_wire())
    # works while locked too: pins live in the server-key class
    app(unlocked, "lock", reason="manual")
    third = soft(unlocked)
    assert pin(unlocked, third, approval=new.approve(
        "passkey.add", third.credential_id, clock=clock).to_wire()) == {"pinned": 3}


def test_approval_verify_checks_pins_and_burns_the_factor_use(unlocked, passkey, clock, item,
                                                             password, secret_value):
    stranger = soft(unlocked)
    token = passkey.approve("draft.approve", "d_1", clock=clock)
    out = app(unlocked, "approval_verify", approval=token.to_wire())
    assert out == {"credential_id": passkey.credential_id, "sign_count": passkey.sign_count}
    assert unlocked.factors.passkeys[passkey.credential_id].sign_count == passkey.sign_count
    with pytest.raises(ApprovalUsed):  # one proof, one use
        app(unlocked, "approval_verify", approval=token.to_wire())
    # a TOTP code that approved a draft cannot also open a secret in the same 30 s
    seed = pyotp.random_base32()
    set_totp(unlocked, seed, password=password)
    code = pyotp.TOTP(seed).at(clock.now())
    assert app(unlocked, "approval_verify",
               approval=totp(unlocked, code, "draft.approve", "d_1").to_wire()) == {}
    with pytest.raises(ApprovalRejected):
        reveal(unlocked, item, "password",
               totp(unlocked, code, "vault.reveal", ApprovalTarget(item, "password")))
    app(unlocked, "lock", reason="manual")  # drafts are approved while the vault is locked
    assert app(unlocked, "approval_verify", approval=passkey.approve(
        "connector.install", "c_1", clock=clock).to_wire())
    for bad in (stranger.approve("draft.approve", "d_1", clock=clock),
                passkey.approve("draft.approve", "d_1", clock=clock, uv=False),
                dataclasses.replace(token, target=ApprovalTarget("d_2")),
                dataclasses.replace(token, proof=None)):
        with pytest.raises(ApprovalRejected):
            app(unlocked, "approval_verify", approval=bad.to_wire())


def test_pins_are_sealed_a_database_writer_cannot_add_a_key(unlocked, passkey, store, clock,
                                                            server_key, password, item):
    """Rows of the app's ``passkey`` table are not even read; and the sealed pin blob
    cannot be forged or swapped without server.key."""
    rogue = SoftPasskey()
    meta = store.load_meta()
    assert passkey.public_key not in meta.passkey_pin
    other = make_engine(clock=clock)  # an attacker's own vault with the rogue key pinned
    other.handle("app", "init", {"password": password})
    pin(other, rogue, password=password)
    meta.passkey_pin = other.store.load_meta().passkey_pin
    store.save_meta(meta)
    again = make_engine(store=store, clock=clock, server_key=server_key)
    rogue.issuer = nonces(again)
    app(again, "unlock", password=password)
    assert app(again, "status")["passkeys"] == 0  # tampered pins verify nothing
    with pytest.raises(ApprovalRejected):
        reveal(again, item, "password",
               rogue.approve("vault.reveal", ApprovalTarget(item, "password"), clock=clock))


def test_assertions_are_bound_to_the_hub_origin(clock, password):
    rp = RelyingParty("hub.example", ("https://hub.example",))
    eng = make_engine(clock=clock, rp=rp)
    eng.handle("app", "init", {"password": password})
    here, elsewhere = soft(eng, rp=rp), soft(eng)  # the second signs for hub.test
    for pk in (here, elsewhere):
        pin(eng, pk, password=password)
    item = app(eng, "add_item", type="note", cls="personal", title="n", fields={"t": "v"})["id"]
    t = ApprovalTarget(item, "t")
    with pytest.raises(ApprovalRejected):
        reveal(eng, item, "t", elsewhere.approve("vault.reveal", t, clock=clock))
    assert reveal(eng, item, "t", here.approve("vault.reveal", t, clock=clock)) == "v"
    assert b64url(here.public_key)


def test_totp_guessing_is_locked_out_across_challenges(unlocked, item, clock, secret_value,
                                                       password):
    seed = pyotp.random_base32()
    set_totp(unlocked, seed, password=password)
    t = ApprovalTarget(item, "password")

    def attempt(code):  # a fresh challenge id and nonce every time
        return reveal(unlocked, item, "password", totp(unlocked, code, "vault.reveal", t))

    right = pyotp.TOTP(seed).at(clock.now())
    wrong = f"{(int(right) + 7) % 1_000_000:06d}"
    for _ in range(5):
        with pytest.raises(ApprovalRejected):
            attempt(wrong)
    with pytest.raises(ApprovalRateLimited):
        attempt(right)  # locked out: even the right code waits
    clock.advance(timedelta(minutes=15))
    assert attempt(pyotp.TOTP(seed).at(clock.now())) == secret_value

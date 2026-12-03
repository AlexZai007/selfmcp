"""``auth/passkeys.py``: registration, assertion, PRF, vault pinning (ARCH §5.4, §6.2)."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

import pytest

from selfmcp_core.contracts.approvals import ApprovalError
from selfmcp_core.testing.fakes import FakeVault
from selfmcp_server.auth.passkeys import PasskeyError, clean_label, prf_result, rp_id_of

pytestmark = [pytest.mark.m3, pytest.mark.approvals]


def test_register_then_assert(h: Any, soft: Any) -> None:
    key = h.enroll(label="  Phone\x00 \n one ")
    recs = h.call(h.mod.passkeys.list, h.owner_id)
    assert [r.label for r in recs] == ["Phone one"] and recs[0].id == key.id
    challenge = secrets.token_bytes(32)
    opts = h.call(h.mod.passkeys.assertion_options, challenge, h.owner_id)
    assert opts["userVerification"] == "required" and opts["rpId"] == "localhost"
    assert [c["id"] for c in opts["allowCredentials"]] == [key.id]
    got = h.call(h.mod.passkeys.verify_assertion, key.get(opts), challenge)
    assert got.user_verified and got.sign_count == key.sign_count and got.prf is None
    assert h.call(h.mod.passkeys.list, h.owner_id)[0].last_used_at is not None


def test_assertion_refusals(h: Any, soft: Any) -> None:
    key = h.enroll()
    challenge = secrets.token_bytes(32)
    opts = h.call(h.mod.passkeys.assertion_options, challenge, h.owner_id)
    verify = h.mod.passkeys.verify_assertion
    good = key.get(opts)
    with pytest.raises(PasskeyError):  # another challenge
        h.call(verify, good, secrets.token_bytes(32))
    with pytest.raises(PasskeyError):  # touched, user not verified
        h.call(verify, key.get(opts, uv=False), challenge)
    with pytest.raises(PasskeyError):  # made for another site
        h.call(verify, key.get(opts, origin="http://localhost.evil.test"), challenge)
    stranger = soft()
    with pytest.raises(PasskeyError):  # a key nobody registered
        h.call(verify, stranger.get({**opts, "allowCredentials": []}), challenge)
    fresh = key.get(opts)
    h.call(verify, fresh, challenge)
    with pytest.raises(PasskeyError):  # replay: the counter did not grow
        h.call(verify, fresh, challenge)
    assert h.call(h.mod.passkeys.revoke, key.credential_id)
    with pytest.raises(PasskeyError):
        h.call(verify, key.get(opts), challenge)
    assert h.call(h.mod.passkeys.list, h.owner_id) == []


def test_registration_refusals(h: Any, soft: Any) -> None:
    pk = h.mod.passkeys
    opts, state = h.call(pk.registration_options, h.owner_id, "owner")
    assert opts["authenticatorSelection"]["userVerification"] == "required"
    assert opts["extensions"] == {"prf": {}}
    key = soft()
    with pytest.raises(PasskeyError):
        h.call(pk.verify_registration, key.create(opts, uv=False), state)
    with pytest.raises(PasskeyError):
        h.call(pk.verify_registration, key.create(opts, origin="https://other.example.test"),
               state)
    with pytest.raises(PasskeyError):
        h.call(pk.verify_registration, key.create(opts), state + "x")
    other_opts, _ = h.call(pk.registration_options, h.owner_id, "owner")
    with pytest.raises(PasskeyError):  # state of one ceremony, credential of another
        h.call(pk.verify_registration, key.create(other_opts), state)
    new = h.call(pk.verify_registration, key.create(opts), state)
    with pytest.raises(PasskeyError):  # a ceremony is single use
        h.call(pk.verify_registration, key.create(opts), state)
    assert pk.new_from_state(pk.new_state(new)) == new
    h.call(pk.add, new)
    with pytest.raises(PasskeyError):  # the same credential twice
        h.call(pk.add, new)
    opts2, _ = h.call(pk.registration_options, h.owner_id, "owner")
    assert [c["id"] for c in opts2["excludeCredentials"]] == [key.id]
    h.clock.advance(timedelta(minutes=6))
    with pytest.raises(PasskeyError):
        h.call(pk.verify_registration, soft().create(opts2), _)


def test_login_ceremony_is_single_use_even_without_a_counter(h: Any, soft: Any) -> None:
    key = h.enroll(soft(counting=False))  # a synced passkey: signCount stays 0
    pk = h.mod.passkeys
    opts, state = h.call(pk.login_options, h.owner_id)
    cred = key.get(opts)
    assert h.call(pk.verify_login, cred, state).passkey.id == key.id
    with pytest.raises(PasskeyError):
        h.call(pk.verify_login, cred, state)
    opts, state = h.call(pk.login_options, h.owner_id)
    cred = key.get(opts)

    async def race() -> list[Any]:
        import asyncio

        return await asyncio.gather(*[pk.verify_login(cred, state) for _ in range(4)],
                                    return_exceptions=True)

    got = h.call(race)  # the same assertion in parallel: one sign-in, not four
    assert sum(not isinstance(g, Exception) for g in got) == 1
    assert all(isinstance(g, PasskeyError) for g in got if isinstance(g, Exception))
    opts, state = h.call(pk.login_options, h.owner_id)
    with pytest.raises(PasskeyError):  # a wrong attempt does not burn the page's options
        h.call(pk.verify_login, key.get(opts, uv=False), state)
    assert h.call(pk.verify_login, key.get(opts), state).passkey.id == key.id
    opts, state = h.call(pk.login_options, h.owner_id)
    h.clock.advance(timedelta(minutes=6))
    with pytest.raises(PasskeyError):
        h.call(pk.verify_login, key.get(opts), state)


def test_prf_salt_per_passkey_and_output(h: Any, soft: Any) -> None:
    key = h.enroll(soft(prf=True))
    plain = h.enroll(soft())
    pk = h.mod.passkeys
    opts, state = h.call(pk.login_options, h.owner_id, prf=True)
    salts = opts["extensions"]["prf"]["evalByCredential"]
    assert set(salts) == {key.id, plain.id} and salts[key.id] != salts[plain.id]
    again, _ = h.call(pk.login_options, h.owner_id, prf=True)
    assert again["extensions"]["prf"]["evalByCredential"] == salts  # stable per key
    cred = key.get(opts)
    got = h.call(pk.verify_login, cred, state)
    assert got.prf is not None and len(got.prf) == 32 and got.prf == prf_result(cred)
    assert repr(got.prf) not in repr(got)
    assert prf_result({"clientExtensionResults": {"prf": {"results": {"first": "AA"}}}}) is None
    assert prf_result({}) is None


def test_pinned_in_vault_and_prf_unlock(make_harness: Any, soft: Any) -> None:
    vault = FakeVault.unlocked()
    h = make_harness(vault=lambda: vault)
    pk = h.mod.passkeys
    first = soft(prf=True)
    opts, state = h.call(pk.registration_options, h.owner_id, "owner")
    new = h.call(pk.verify_registration, first.create(opts), state)
    with pytest.raises(Exception, match=r"password|credentials"):
        h.call(pk.add, new)  # vaultd: the first key needs the vault password
    assert h.call(pk.list, h.owner_id) == []  # refused by the vault = not stored
    h.call(pk.add, new, password=vault.state.password, label="Laptop")
    assert [p.credential_id for p in h.call(vault.passkey_list)] == [first.id]

    opts, state = h.call(pk.registration_options, h.owner_id, "owner")
    second = h.call(pk.verify_registration, soft().create(opts), state)
    with pytest.raises(ApprovalError):  # a later key needs a passkey.add approval
        h.call(pk.add, second)
    assert len(h.call(pk.list, h.owner_id)) == 1

    opts, state = h.call(pk.login_options, h.owner_id, prf=True)
    got = h.call(pk.verify_login, first.get(opts), state)
    with pytest.raises(Exception, match=r"password|approval"):
        h.call(pk.enroll_prf, got)  # vaultd: a new way in needs the owner's own proof
    assert h.call(pk.enroll_prf, got, password=vault.state.password) is True
    h.call(vault.lock)
    assert h.call(vault.status).locked
    opts, state = h.call(pk.login_options, h.owner_id, prf=True)
    got = h.call(pk.verify_login, first.get(opts), state)
    assert not h.call(pk.unlock_vault, got).locked
    with pytest.raises(Exception, match=r"password|approval"):
        h.call(pk.revoke, first.credential_id)  # ... and so does removing a key
    assert len(h.call(pk.list, h.owner_id)) == 1  # refused by the vault = not revoked
    h.call(pk.revoke, first.credential_id, password=vault.state.password)
    assert h.call(vault.passkey_list) == [] and h.call(pk.list, h.owner_id) == []


def test_helpers() -> None:
    assert clean_label(None) == "Passkey" and len(clean_label("x" * 200)) == 60
    assert rp_id_of("https://Hub.Example.test:8443/x") == "hub.example.test"
    with pytest.raises(ValueError):
        rp_id_of("nonsense")

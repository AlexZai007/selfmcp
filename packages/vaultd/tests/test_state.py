"""Unlock, lock and the relock clock (ARCH §6.3, ADR 0002 Q2). Time travel only."""

from datetime import timedelta

import pytest

from selfmcp_core.contracts.approvals import b64url
from selfmcp_core.contracts.secrets import VaultLocked
from selfmcp_core.contracts.vault import (
    DEFAULT_MAX_UNLOCK_S,
    DEFAULT_RELOCK_S,
    VaultBadCredentials,
    VaultConflict,
    VaultForbidden,
    VaultInvalidParams,
    VaultRateLimited,
    VaultUninitialized,
)
from selfmcp_vaultd.testing import SoftPasskey, make_engine

from .conftest import app, pin

pytestmark = [pytest.mark.m3, pytest.mark.vault]
DAY = timedelta(days=1)


def test_init_unlocks_and_returns_recovery_phrase_once(engine, password):
    assert app(engine, "status")["state"] == "uninitialized"
    with pytest.raises(VaultUninitialized):
        app(engine, "unlock", password=password)
    phrase = app(engine, "init", password=password)["recovery_phrase"]
    assert len(phrase.split()) == 24
    st = app(engine, "status")
    assert st["state"] == "unlocked" and st["service_ready"]
    assert (st["relock_after_s"], st["max_unlock_s"]) == (DEFAULT_RELOCK_S, DEFAULT_MAX_UNLOCK_S)
    with pytest.raises(VaultConflict):
        app(engine, "init", password=password)
    with pytest.raises(VaultInvalidParams):
        make_engine().handle("app", "init", {"password": "short"})


def test_password_recovery_and_wrong_credentials(unlocked, password, store):
    phrase = None
    app(unlocked, "lock", reason="manual")
    assert app(unlocked, "status")["locked_reason"] == "manual"
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "unlock", password=password + "x")
    assert app(unlocked, "unlock", password=password)["state"] == "unlocked"
    # nothing at rest contains the password or lets the phrase be skipped
    meta = store.load_meta()
    assert password.encode() not in (meta.wrapped_vk + meta.wrapped_vk_recovery)
    e2 = make_engine()
    phrase = e2.handle("app", "init", {"password": password})["recovery_phrase"]
    e2.handle("app", "lock", {"reason": "manual"})
    with pytest.raises(VaultBadCredentials):
        e2.handle("app", "unlock", {"recovery_phrase": phrase.rsplit(" ", 1)[0] + " zoo"})
    assert e2.handle("app", "unlock", {"recovery_phrase": phrase})["state"] == "unlocked"
    with pytest.raises(VaultInvalidParams):
        e2.handle("app", "unlock", {})


def test_unlock_is_rate_limited_before_hashing(unlocked, password, clock, monkeypatch):
    from selfmcp_vaultd import crypto

    app(unlocked, "lock", reason="manual")
    for _ in range(5):
        with pytest.raises(VaultBadCredentials):
            app(unlocked, "unlock", password="wrong " + password)
    calls = []
    real = crypto.password_kek
    monkeypatch.setattr(crypto, "password_kek", lambda *a: calls.append(1) or real(*a))
    with pytest.raises(VaultRateLimited):
        app(unlocked, "unlock", password=password)  # even the right one, and no KDF ran
    assert calls == []
    clock.advance(timedelta(minutes=5))
    assert app(unlocked, "unlock", password=password)["state"] == "unlocked"
    assert calls == [1]


def test_relocks_after_configured_inactivity(unlocked, clock):
    app(unlocked, "set_policy", relock_after_s=3600)
    clock.advance(timedelta(minutes=59))
    assert app(unlocked, "status")["state"] == "unlocked"  # status is not activity
    clock.advance(timedelta(minutes=1))
    st = app(unlocked, "status")
    assert (st["state"], st["locked_reason"]) == ("locked", "inactivity")
    assert not unlocked.unlocked and unlocked._vk is None  # key gone from memory
    with pytest.raises(VaultLocked):
        app(unlocked, "add_item", type="note", cls="personal", title="t", fields={"a": "b"})


def test_default_is_seven_days_and_touch_resets_it(unlocked, clock):
    for _ in range(3):  # 18 days of use: a tool call every 6 days keeps it open
        clock.advance(6 * DAY)
        assert app(unlocked, "touch")["state"] == "unlocked"
    clock.advance(7 * DAY - timedelta(seconds=1))
    assert app(unlocked, "status")["state"] == "unlocked"
    clock.advance(timedelta(seconds=1))
    assert app(unlocked, "status")["locked_reason"] == "inactivity"


def test_absolute_lifetime_30_days_despite_activity(unlocked, clock):
    for _ in range(29):
        clock.advance(DAY)
        assert app(unlocked, "touch")["state"] == "unlocked"
    st = app(unlocked, "status")
    assert st["relock_at"] == (clock.now() + DAY).isoformat()  # min(inactivity, lifetime)
    clock.advance(DAY)
    st = app(unlocked, "touch")
    assert (st["state"], st["locked_reason"]) == ("locked", "max_lifetime")


def test_worker_activity_does_not_keep_the_vault_open(unlocked, clock):
    """ARCH §6.3: activity is an owner tool call. A background job cannot touch."""
    app(unlocked, "set_policy", relock_after_s=3600)
    for _ in range(3):
        clock.advance(timedelta(minutes=30))
        with pytest.raises(VaultForbidden):
            unlocked.handle("worker", "touch", {})
    assert app(unlocked, "status")["locked_reason"] == "inactivity"


def test_policy_bounds_and_lifetime_can_be_switched_off(unlocked, clock, password):
    for bad in ({"relock_after_s": 3599}, {"relock_after_s": 90 * 86400 + 1},
                {"max_unlock_s": -1}, {"relock_after_s": True}, {"max_unlock_s": 3599},
                {"max_unlock_s": 10**12}, {"max_unlock_s": 90 * 86400 + 1},
                {"relock_after_s": 7200, "max_unlock_s": 10**18}):
        with pytest.raises(VaultInvalidParams):
            app(unlocked, "set_policy", **bad)
        st = app(unlocked, "status")  # nothing was saved: the daemon still answers
        assert (st["relock_after_s"], st["max_unlock_s"]) == (7 * 86400, 30 * 86400)
        unlocked.tick()
    for no_proof in ({}, {"password": password + "x"}):  # off is the owner's call
        with pytest.raises(VaultBadCredentials):
            app(unlocked, "set_policy", max_unlock_s=0, **no_proof)
    assert app(unlocked, "status")["max_unlock_s"] == 30 * 86400
    app(unlocked, "set_policy", max_unlock_s=0, relock_after_s=90 * 86400, password=password)
    for _ in range(40):
        clock.advance(DAY)
        assert app(unlocked, "touch")["state"] == "unlocked"
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultLocked):
        app(unlocked, "set_policy", relock_after_s=7200)  # needs unlocked


def test_lock_now_lost_device_and_unknown_reason(unlocked, password):
    st = app(unlocked, "lock", reason="lost_device")
    assert (st["state"], st["locked_reason"]) == ("locked", "lost_device")
    assert app(unlocked, "lock", reason="manual")["locked_reason"] == "lost_device"  # no-op
    with pytest.raises(VaultInvalidParams):
        app(unlocked, "lock", reason="because")
    assert app(unlocked, "unlock", password=password)["locked_reason"] is None


def test_restart_always_comes_back_locked(unlocked, store, clock, server_key, password):
    again = make_engine(store=store, clock=clock, server_key=server_key)
    st = app(again, "status")
    assert (st["state"], st["locked_reason"]) == ("locked", "restart")
    assert app(again, "unlock", password=password)["state"] == "unlocked"
    # the relock policy is persisted, the keys are not
    app(again, "set_policy", relock_after_s=7200)
    third = make_engine(store=store, clock=clock, server_key=server_key)
    assert app(third, "status")["relock_after_s"] == 7200


def test_timer_tick_zeroes_keys_without_any_call(unlocked, clock):
    key = unlocked._vk
    clock.advance(8 * DAY)
    unlocked.tick()
    assert unlocked._vk is None and not key.alive


def test_change_password_rewraps_the_same_vault(unlocked, password):
    item = app(unlocked, "add_item", type="note", cls="personal", title="n",
               fields={"text": "kept"})
    new = password + "-new"
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "change_password", old=new, new=new)
    assert app(unlocked, "change_password", old=password, new=new) == {
        "prf_passkeys": 0, "recovery": True}
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "unlock", password=password)
    app(unlocked, "unlock", password=new)
    assert unlocked._fields(unlocked.store.get_item(item["id"])) == {"text": "kept"}


def test_passkey_prf_unlocks_in_one_tap(unlocked, passkey, password):
    other = SoftPasskey()
    app(unlocked, "prf_enroll", credential_id=passkey.credential_id, prf=b64url(passkey.prf()),
        password=password)
    st = app(unlocked, "status")
    assert (st["passkeys"], st["prf_passkeys"]) == (1, 1)
    assert app(unlocked, "passkey_list")["passkeys"][0]["prf"] is True
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "unlock", credential_id=passkey.credential_id, prf=b64url(other.prf()))
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "unlock", credential_id=other.credential_id, prf=b64url(passkey.prf()))
    assert app(unlocked, "unlock", credential_id=passkey.credential_id,
               prf=b64url(passkey.prf()))["state"] == "unlocked"
    # unpinning removes the PRF wrap with the key
    app(unlocked, "passkey_unpin", credential_id=passkey.credential_id, password=password)
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "unlock", credential_id=passkey.credential_id,
            prf=b64url(passkey.prf()))


def test_first_passkey_needs_the_password(unlocked, password):
    pk = SoftPasskey()
    with pytest.raises(VaultBadCredentials):
        pin(unlocked, pk)
    with pytest.raises(VaultBadCredentials):
        pin(unlocked, pk, password=password + "x")
    assert pin(unlocked, pk, password=password) == {"pinned": 1}
    with pytest.raises(VaultInvalidParams):
        app(unlocked, "passkey_pin", credential_id="c", public_key=b64url(b"not cose"),
            sign_count=0, label="x", password=password)


def test_rotate_recovery_replaces_the_phrase_and_keeps_the_vault(engine, password):
    old = app(engine, "init", password=password)["recovery_phrase"]
    item = app(engine, "add_item", type="note", cls="personal", title="n",
               fields={"text": "kept"})
    app(engine, "lock", reason="manual")
    with pytest.raises(VaultBadCredentials):
        app(engine, "rotate_recovery", password=password + "-wrong")
    new = app(engine, "rotate_recovery", password=password)["recovery_phrase"]  # locked: ok
    assert len(new.split()) == 24 and new != old
    with pytest.raises(VaultBadCredentials):
        app(engine, "unlock", recovery_phrase=old)
    app(engine, "unlock", recovery_phrase=new)
    assert engine._fields(engine.store.get_item(item["id"])) == {"text": "kept"}
    with pytest.raises(VaultForbidden):
        engine.handle("worker", "rotate_recovery", {"password": password})

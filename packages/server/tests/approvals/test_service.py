"""``Approvals``: challenge -> verify -> consume (ADR 0040 #1-#3, ARCH §7.1)."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any

import pytest

from selfmcp_core.contracts.approvals import (
    ApprovalMismatch,
    ApprovalRateLimited,
    ApprovalRejected,
    ApprovalTarget,
    ApprovalToken,
    ApprovalUsed,
    ChallengeExpired,
    ChallengeNotFound,
    PasskeyProof,
    TotpProof,
    b64url,
    challenge_digest,
)
from selfmcp_core.contracts.vault import VaultUnavailable, VaultUninitialized

pytestmark = [pytest.mark.m3, pytest.mark.approvals]


def approve(h: Any, key: Any, action: str = "draft.approve", target: Any = "d_1") -> Any:
    ch = h.call(h.mod.service.challenge, action, target)
    return ch, h.call(h.mod.service.verify, ch.id, PasskeyProof(key.get(ch.public_key)))


def test_passkey_approval_is_bound_and_single_use(h: Any) -> None:
    key = h.enroll()
    svc = h.mod.service
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    assert ch.methods == ("passkey", "totp")
    assert ch.public_key["challenge"] == b64url(ch.challenge)
    assert ch.challenge == challenge_digest("draft.approve", "d_1", ch.nonce)
    proof = PasskeyProof(key.get(ch.public_key))
    token = h.call(svc.verify, ch.id, proof)
    assert token.method == "passkey" and token.credential_id == key.id
    assert token.verified_by == "app" and token.proof is None
    with pytest.raises(ApprovalUsed):  # a verified challenge is burned
        h.call(svc.verify, ch.id, proof)
    with pytest.raises(ApprovalMismatch):  # another draft
        h.call(svc.consume, token, "draft.approve", "d_2")
    with pytest.raises(ApprovalMismatch):  # another action
        h.call(svc.consume, token, "connector.install", "d_1")
    forged = dataclasses.replace(token, target=ApprovalTarget("d_2"))
    with pytest.raises(ApprovalMismatch):  # an edited token object
        h.call(svc.consume, forged, "draft.approve", "d_2")
    with pytest.raises(ApprovalMismatch):  # right fields, nonce not from the server
        h.call(svc.consume, dataclasses.replace(token, nonce=bytes(32)), "draft.approve", "d_1")
    h.call(svc.consume, token, "draft.approve", "d_1")
    with pytest.raises(ApprovalUsed):
        h.call(svc.consume, token, "draft.approve", "d_1")


def test_assertion_for_one_target_does_not_approve_another(h: Any) -> None:
    key = h.enroll()
    svc = h.mod.service
    a = h.call(svc.challenge, "draft.approve", "d_1")
    b = h.call(svc.challenge, "draft.approve", "d_2")
    with pytest.raises(ApprovalRejected):
        h.call(svc.verify, b.id, PasskeyProof(key.get(a.public_key)))
    with pytest.raises(ApprovalRejected):  # touched without user verification
        h.call(svc.verify, b.id, PasskeyProof(key.get(b.public_key, uv=False)))
    with pytest.raises(ApprovalRejected):  # junk in place of a credential
        h.call(svc.verify, b.id, PasskeyProof({"id": key.id, "response": {}}))
    assert h.call(svc.verify, b.id, PasskeyProof(key.get(b.public_key)))  # not burned
    with pytest.raises(ChallengeNotFound):
        h.call(svc.verify, "ch_missing", TotpProof("000000"))
    with pytest.raises(ValueError):
        h.call(svc.challenge, "made.up", "x")


def test_expiry_of_challenge_and_token(h: Any) -> None:
    key = h.enroll()
    svc = h.mod.service
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    proof = PasskeyProof(key.get(ch.public_key))
    h.clock.advance(timedelta(minutes=5, seconds=1))
    with pytest.raises(ChallengeExpired):
        h.call(svc.verify, ch.id, proof)
    _, token = approve(h, key)
    h.clock.advance(timedelta(seconds=61))
    with pytest.raises(ChallengeExpired):
        h.call(svc.consume, token, "draft.approve", "d_1")
    # a token object with a later expiry does not help: the stored row decides
    late = dataclasses.replace(token, expires_at=token.expires_at + timedelta(hours=1))
    with pytest.raises(ChallengeExpired):
        h.call(svc.consume, late, "draft.approve", "d_1")


def test_five_wrong_proofs_lock_a_challenge(h: Any) -> None:
    key = h.enroll()
    svc = h.mod.service
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    for _ in range(5):
        with pytest.raises(ApprovalRejected):
            h.call(svc.verify, ch.id, PasskeyProof(key.get(ch.public_key, uv=False)))
    with pytest.raises(ApprovalRateLimited):  # even the right proof, now
        h.call(svc.verify, ch.id, PasskeyProof(key.get(ch.public_key)))


def test_totp_fallback_and_replay(h: Any) -> None:
    svc = h.mod.service
    ch = h.call(svc.challenge, "connector.install", "d_9")
    assert ch.methods == ("totp",) and ch.public_key is None
    with pytest.raises(ApprovalRejected):
        h.call(svc.verify, ch.id, TotpProof("12"))
    code = h.totp()
    token = h.call(svc.verify, ch.id, TotpProof(code))
    assert token.method == "totp" and token.credential_id is None
    h.call(svc.consume, token, "connector.install", "d_9")
    again = h.call(svc.challenge, "connector.install", "d_9")
    with pytest.raises(ApprovalRejected):  # the same code never works twice
        h.call(svc.verify, again.id, TotpProof(code))
    with pytest.raises(ApprovalRejected):  # passkey proof on a challenge without passkeys
        h.call(svc.verify, again.id, PasskeyProof({"id": "x"}))


def test_wrong_totp_codes_lock_across_challenges(h: Any) -> None:
    svc = h.mod.service
    for _ in range(5):
        ch = h.call(svc.challenge, "draft.approve", "d_1")  # a new page load each time
        with pytest.raises(ApprovalRejected):
            h.call(svc.verify, ch.id, TotpProof("000000"))
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    with pytest.raises(ApprovalRateLimited):
        h.call(svc.verify, ch.id, TotpProof(h.totp()))
    h.clock.advance(timedelta(minutes=16))
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    assert h.call(svc.verify, ch.id, TotpProof(h.totp()))


class CountingTotp:
    """A TOTP factor that only counts how many codes reached it."""

    def __init__(self, right: str = "") -> None:
        self.right, self.checked = right, 0

    async def available(self) -> bool:
        return True

    async def check(self, code: str, *, burn: bool) -> bool:
        import asyncio

        self.checked += 1
        await asyncio.sleep(0.01)  # the await a real check has (a DB read)
        return bool(self.right) and code == self.right


def test_parallel_wrong_codes_cannot_outrun_the_limits(make_harness: Any) -> None:
    """The limits are reserved before the code is checked: 60 guesses sent at once are
    not 60 guesses (ADR 0045 #11)."""
    import asyncio

    totp = CountingTotp()
    h = make_harness(totp=totp)
    svc = h.mod.service

    async def burst(ids: list[str]) -> list[str]:
        got = await asyncio.gather(*(svc.verify(i, TotpProof("000000")) for i in ids),
                                   return_exceptions=True)
        return [type(g).__name__ for g in got]

    one = h.call(svc.challenge, "draft.approve", "d_1")
    names = h.call(burst, [one.id] * 60)
    assert totp.checked <= 5 and names.count("ApprovalRejected") == totp.checked
    assert names.count("ApprovalRateLimited") == 60 - totp.checked
    assert h.call(svc.store.get, one.id).failures == totp.checked

    # a new challenge per guess (every page load opens one): the lockout still holds
    before = totp.checked
    many = [h.call(svc.challenge, "draft.approve", "d_1").id for _ in range(40)]
    names = h.call(burst, many)
    assert totp.checked <= 5 and names.count("ApprovalRejected") == totp.checked - before
    assert names.count("ApprovalRateLimited") == 40 - (totp.checked - before)
    # refused without a check = not counted against the challenge
    assert h.call(svc.store.get, many[-1]).failures == 0


def test_a_right_code_among_parallel_wrong_ones(make_harness: Any) -> None:
    import asyncio

    right = "".join(str(d) for d in (4, 2, 4, 2, 4, 2))
    totp = CountingTotp(right)
    h = make_harness(totp=totp)
    svc = h.mod.service
    ch = h.call(svc.challenge, "draft.approve", "d_1")

    async def burst() -> list[Any]:
        codes = ["000000"] * 2 + [right] + ["000000"] * 2  # five: each gets its attempt
        return await asyncio.gather(*(svc.verify(ch.id, TotpProof(c)) for c in codes),
                                    return_exceptions=True)

    got = h.call(burst)
    tokens = [g for g in got if isinstance(g, ApprovalToken)]
    assert len(tokens) == 1
    # whatever the order: no code is checked after the token, only wrong ones are counted
    names = [type(g).__name__ for g in got]
    assert names.count("ApprovalRejected") == totp.checked - 1
    assert names.count("ApprovalUsed") == 5 - totp.checked
    assert h.call(svc.store.get, ch.id).failures == totp.checked - 1
    h.call(svc.consume, tokens[0], "draft.approve", "d_1")


def test_fifth_attempt_may_still_be_the_right_one(h: Any) -> None:
    key = h.enroll()
    svc = h.mod.service
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    for _ in range(4):
        with pytest.raises(ApprovalRejected):
            h.call(svc.verify, ch.id, PasskeyProof(key.get(ch.public_key, uv=False)))
    assert h.call(svc.verify, ch.id, PasskeyProof(key.get(ch.public_key)))
    assert h.call(svc.store.get, ch.id).failures == 4


def test_rate_limits_are_keyed_by_network(make_harness: Any) -> None:
    from selfmcp_server.modules.approvals.network import rate_key

    assert rate_key("2001:db8:1:2:aaaa::1") == rate_key("2001:db8:1:2:bbbb::9")
    assert rate_key("2001:db8:1:3::1") != rate_key("2001:db8:1:2::1")
    assert rate_key("192.0.2.10") == "192.0.2.10" != rate_key("192.0.2.11")
    assert rate_key("::ffff:192.0.2.10") == "192.0.2.10"
    assert rate_key("testclient") == "testclient" and rate_key(None) is None
    hosts = iter(f"2001:db8:1:2::{n:x}" for n in range(1, 500))
    h = make_harness()
    svc = h.mod.service
    svc._ip = lambda: next(hosts)  # a new address in one /64 on every request
    svc._challenge_rate.limit = 3
    for _ in range(3):
        h.call(svc.challenge, "draft.approve", "d_1")
    with pytest.raises(ApprovalRateLimited):
        h.call(svc.challenge, "draft.approve", "d_1")


def test_vault_actions_are_passkey_only_until_vaultd_has_the_totp_secret(
        make_harness: Any) -> None:
    h = make_harness()
    key = h.enroll()
    svc = h.mod.service
    assert h.call(svc.challenge, "draft.approve", "d_1").methods == ("passkey", "totp")
    ch = h.call(svc.challenge, "vault.reveal", ApprovalTarget("it_1", "password"))
    assert ch.methods == ("passkey",)
    with pytest.raises(ApprovalRejected):
        h.call(svc.verify, ch.id, TotpProof(h.totp()))
    assert h.call(svc.verify, ch.id, PasskeyProof(key.get(ch.public_key))).proof is not None
    svc._vault_totp = True  # what SELFMCP_APPROVALS_VAULT_TOTP=1 sets
    assert "totp" in h.call(svc.challenge, "vault.totp", "it_1").methods


def test_codes_for_vault_actions_follow_vaultd_status(make_harness: Any) -> None:
    """ADR 0095: once vaultd holds the TOTP secret (Security screen, ``totp_set``) its
    actions offer a typed code without any setting; passkey-only app actions are not
    touched (the panel's ``require_passkey`` filters those)."""
    h = make_harness()
    h.enroll()
    svc = h.mod.service

    class Status:
        def __init__(self, totp: bool) -> None:
            self.totp = totp

    class Vault:
        totp = False

        async def status(self) -> Any:
            return Status(self.totp)

        async def approval_challenge(self, action: str, target: Any) -> Any:
            return b"n" * 32, None

    vault = Vault()
    svc._vault = lambda: vault
    assert h.call(svc.challenge, "vault.reveal", ApprovalTarget("it_1", "pw")).methods \
        == ("passkey",)
    vault.totp = True
    assert h.call(svc.challenge, "vault.reveal", ApprovalTarget("it_1", "pw")).methods \
        == ("passkey", "totp")

    class Broken(Vault):
        async def status(self) -> Any:
            raise OSError("vaultd down")

    svc._vault = lambda: Broken()
    assert h.call(svc.challenge, "vault.totp", "it_1").methods == ("passkey",)


def test_vault_actions_carry_the_proof_and_are_not_consumed_by_the_app(h: Any) -> None:
    key = h.enroll()
    svc = h.mod.service
    target = ApprovalTarget("v_1", field="password")
    ch, token = approve(h, key, "vault.reveal", target)
    assert token.verified_by == "vaultd" and isinstance(token.proof, PasskeyProof)
    wire = ApprovalToken.from_wire(token.to_wire())
    assert wire.proof == token.proof and wire.target == target
    with pytest.raises(ApprovalMismatch):
        h.call(svc.consume, token, "vault.reveal", target)
    # TOTP for a vault action is pre-checked without burning the step: vaultd burns it
    svc._vault_totp = True
    ch = h.call(svc.challenge, "vault.totp", "v_2")
    code = h.totp()
    token = h.call(svc.verify, ch.id, TotpProof(code))
    assert isinstance(token.proof, TotpProof) and token.proof.code == code
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    assert h.call(svc.verify, ch.id, TotpProof(code))  # step was still unclaimed


class StubVault:
    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.seen = error, []

    async def approval_verify(self, approval: ApprovalToken) -> dict[str, Any]:
        self.seen.append(approval)
        if self.error is not None:
            raise self.error
        return {}


@pytest.mark.parametrize("error,ok", [
    (None, True), (VaultUninitialized("x"), True),
    (ApprovalRejected("x"), False), (VaultUnavailable("x"), False)])
def test_key_must_be_pinned_in_vaultd(make_harness: Any, error: Any, ok: bool) -> None:
    vault = StubVault()
    h = make_harness(vault=lambda: vault)
    # enroll without the vault in the way, then let the vault answer
    vault.passkey_pin = None  # type: ignore[attr-defined]
    h.mod.passkeys._vault = lambda: None
    key = h.enroll()
    vault.error = error
    svc = h.mod.service
    ch = h.call(svc.challenge, "draft.approve", "d_1")
    proof = PasskeyProof(key.get(ch.public_key))
    if ok:
        token = h.call(svc.verify, ch.id, proof)
        assert token.proof is None
        assert vault.seen[0].proof == proof and vault.seen[0].action == "draft.approve"
    else:
        with pytest.raises(ApprovalRejected):
            h.call(svc.verify, ch.id, proof)
        with pytest.raises(ApprovalMismatch):  # nothing was verified, nothing to consume
            h.call(svc.consume, vault.seen[0], "draft.approve", "d_1")


def test_audit_and_gc(h: Any) -> None:
    if h.kind != "memory":
        pytest.skip("reads the memory auth store")
    key = h.enroll()
    _, token = approve(h, key)
    h.call(h.mod.service.consume, token, "draft.approve", "d_1")
    kinds = [e["kind"] for e in h.auth.store.events]
    assert kinds[-2:] == ["approval.verified", "approval.consumed"]
    assert h.call(h.mod.service.gc) == 0
    h.clock.advance(timedelta(days=2))
    assert h.call(h.mod.service.gc) == 1


def test_grant_by_bot_only_for_bot_actions_and_single_use(h: Any) -> None:
    """ADR 0102: a Telegram button becomes a single-use token for one (action, target);
    passkey, TOTP, vault policy and other floor actions are never granted."""
    svc = h.mod.service
    token = h.call(svc.grant_by_bot, "draft.approve", "d_tg")
    assert token.method == "telegram" and token.verified_by == "app" and token.proof is None
    with pytest.raises(ApprovalMismatch):
        h.call(svc.consume, token, "draft.approve", "d_other")
    h.call(svc.consume, token, "draft.approve", "d_tg")
    with pytest.raises(ApprovalUsed):
        h.call(svc.consume, token, "draft.approve", "d_tg")
    for action in ("passkey.add", "totp.set", "vault.policy", "vault.bind",
                   "connection.widen", "export", "device.register", "notify.enable"):
        with pytest.raises(ApprovalMismatch):
            h.call(svc.grant_by_bot, action, "x")

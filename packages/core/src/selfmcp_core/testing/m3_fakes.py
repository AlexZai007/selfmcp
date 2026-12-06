"""In-memory fakes of the M3 contracts (ADR 0040): approvals, vaultd, Inbox, taint, panel
sessions. Deterministic, no crypto worth the name: they model *policy* (roles, lock state,
single use, fresh-item rule), which is what other workstreams must not get wrong.

A fake passkey is ``FakeAuthenticator``: its "public key" is a shared HMAC key, its
assertion carries the challenge, a ``uv`` flag and an HMAC. ``FakeApprovals`` and
``FakeVault`` verify it the same way, so a token minted by one is accepted by the other
exactly when the real pair would accept it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import os
import secrets
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Concatenate
from uuid import UUID

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import (
    CHALLENGE_TTL,
    NONCE_BYTES,
    TOKEN_TTL,
    VAULT_VERIFIED_ACTIONS,
    ApprovalAction,
    ApprovalMismatch,
    ApprovalProof,
    ApprovalRateLimited,
    ApprovalRejected,
    ApprovalTarget,
    ApprovalToken,
    ApprovalUsed,
    Challenge,
    ChallengeExpired,
    ChallengeNotFound,
    PasskeyProof,
    TotpProof,
    b64url,
    challenge_digest,
)
from selfmcp_core.contracts.inbox import (
    InboxItem,
    InboxKind,
    InboxStatus,
    TaintReason,
)
from selfmcp_core.contracts.panel import FRESH_TTL, SESSION_TTL, LoginMethod, PanelSession
from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound, VaultLocked
from selfmcp_core.contracts.vault import (
    DEFAULT_MAX_UNLOCK_S,
    DEFAULT_RELOCK_S,
    MAX_RELOCK_S,
    MIN_RELOCK_S,
    REVEAL_TARGET,
    ItemType,
    LockReason,
    PinnedPasskey,
    SealPurpose,
    SecretClass,
    TotpCode,
    VaultBadCredentials,
    VaultConflict,
    VaultError,
    VaultInvalidParams,
    VaultItemMeta,
    VaultRole,
    VaultStatus,
    VaultUnavailable,
    VaultUninitialized,
    bind_target,
    check_role,
    policy_target,
    policy_widens,
)
from selfmcp_core.scrub import Scrubber

MAX_PROOF_FAILURES = 5


# ------------------------------------------------------------------ fake factors

def fake_totp(secret: str, now: datetime, *, step_offset: int = 0) -> str:
    """Six digits that change every 30 s. Not RFC 6238; fakes only."""
    step = int(now.timestamp()) // 30 + step_offset
    digest = hashlib.sha256(f"{secret}:{step}".encode()).digest()
    return f"{int.from_bytes(digest[:4], 'big') % 1_000_000:06d}"


@dataclass
class FakeAuthenticator:
    """A fake passkey. ``sign`` plays the human touching the sensor; ``uv=False`` plays an
    assertion without user verification, which must never approve anything."""

    credential_id: str = field(default_factory=lambda: b64url(secrets.token_bytes(16)))
    key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)
    label: str = "Fake passkey"
    sign_count: int = 0

    @property
    def public_key(self) -> bytes:
        return self.key  # symmetric on purpose: a fake

    def sign(self, challenge: bytes | Challenge, *, uv: bool = True) -> PasskeyProof:
        raw = challenge.challenge if isinstance(challenge, Challenge) else challenge
        self.sign_count += 1
        sig = hmac.new(self.key, raw + bytes([uv]), hashlib.sha256).digest()
        return PasskeyProof({
            "id": self.credential_id, "rawId": self.credential_id, "type": "public-key",
            "response": {"challenge": b64url(raw), "uv": uv, "signature": b64url(sig),
                         "signCount": self.sign_count}})


def _check_passkey(proof: PasskeyProof, challenge: bytes,
                   keys: Mapping[str, bytes]) -> str:
    cred = proof.credential
    cid = str(cred.get("id", ""))
    resp = cred.get("response") or {}
    key = keys.get(cid)
    if key is None or resp.get("uv") is not True or resp.get("challenge") != b64url(challenge):
        raise ApprovalRejected("approval rejected")
    want = b64url(hmac.new(key, challenge + bytes([True]), hashlib.sha256).digest())
    if not hmac.compare_digest(want, str(resp.get("signature", ""))):
        raise ApprovalRejected("approval rejected")
    return cid


# ------------------------------------------------------------------ approvals

class FakeApprovals:
    """``ApprovalService`` in memory. Register factors with ``add_passkey`` / ``totp_secret``.

    For ``VAULT_VERIFIED_ACTIONS`` it behaves like the real app component: it checks the
    challenge and passes the proof on inside the token (``verified_by="vaultd"``);
    ``FakeVault`` is the one that verifies and consumes it.
    """

    def __init__(self, *, clock: Clock = system_clock, totp_secret: str | None = None,
                 passkeys: Sequence[FakeAuthenticator] = ()) -> None:
        self.clock = clock
        self.totp_secret = totp_secret
        self.keys: dict[str, bytes] = {a.credential_id: a.public_key for a in passkeys}
        self.challenges: dict[str, Challenge] = {}
        self.verified: set[str] = set()
        self.consumed: set[str] = set()
        self.failures: dict[str, int] = {}
        self.used_totp: set[str] = set()
        self.log: list[tuple[str, str, str]] = []  # (event, action, target id)

    def add_passkey(self, auth: FakeAuthenticator) -> FakeAuthenticator:
        self.keys[auth.credential_id] = auth.public_key
        return auth

    async def challenge(self, action: ApprovalAction,
                        target: ApprovalTarget | str) -> Challenge:
        t = ApprovalTarget.of(target)
        now = self.clock.now()
        nonce = secrets.token_bytes(NONCE_BYTES)
        raw = challenge_digest(action, t, nonce)  # also validates the action
        methods = (("passkey",) if self.keys else ()) + (("totp",) if self.totp_secret else ())
        ch = Challenge(
            id=ids.challenge_id(), action=action, target=t, nonce=nonce, created_at=now,
            expires_at=now + CHALLENGE_TTL, methods=methods,  # type: ignore[arg-type]
            public_key={"challenge": b64url(raw), "rpId": "localhost",
                        "userVerification": "required",
                        "allowCredentials": [{"type": "public-key", "id": c}
                                             for c in self.keys]})
        self.challenges[ch.id] = ch
        self.log.append(("challenge", action, t.id))
        return ch

    async def verify(self, challenge_id: str, proof: ApprovalProof) -> ApprovalToken:
        ch = self.challenges.get(challenge_id)
        if ch is None:
            raise ChallengeNotFound(challenge_id)
        now = self.clock.now()
        if challenge_id in self.verified:
            raise ApprovalUsed("challenge already used")
        if now >= ch.expires_at:
            raise ChallengeExpired("challenge expired")
        if self.failures.get(challenge_id, 0) >= MAX_PROOF_FAILURES:
            raise ApprovalRateLimited("too many attempts")
        vault_side = ch.action in VAULT_VERIFIED_ACTIONS
        cid: str | None = None
        try:
            if isinstance(proof, PasskeyProof):
                cid = _check_passkey(proof, ch.challenge, self.keys)
            elif isinstance(proof, TotpProof):
                self._check_totp(proof.code, now, burn=not vault_side)
            else:
                raise ApprovalRejected("approval rejected")
        except ApprovalRejected:
            self.failures[challenge_id] = self.failures.get(challenge_id, 0) + 1
            self.log.append(("rejected", ch.action, ch.target.id))
            raise
        self.verified.add(challenge_id)
        self.log.append(("verified", ch.action, ch.target.id))
        return ApprovalToken(
            challenge_id=ch.id, action=ch.action, target=ch.target, method=proof.method,
            nonce=ch.nonce, issued_at=now, expires_at=now + TOKEN_TTL,
            verified_by="vaultd" if vault_side else "app", credential_id=cid,
            proof=proof if vault_side else None)

    def _check_totp(self, code: str, now: datetime, *, burn: bool) -> None:
        if self.totp_secret is None or code in self.used_totp:
            raise ApprovalRejected("approval rejected")
        if code not in {fake_totp(self.totp_secret, now, step_offset=o) for o in (-1, 0, 1)}:
            raise ApprovalRejected("approval rejected")
        if burn:
            self.used_totp.add(code)

    async def consume(self, token: ApprovalToken, action: ApprovalAction,
                      target: ApprovalTarget | str) -> None:
        if not token.covers(action, target) or token.challenge_id not in self.verified:
            raise ApprovalMismatch("approval is for something else")
        if action in VAULT_VERIFIED_ACTIONS:
            raise ApprovalMismatch("vault approvals are consumed by vaultd")
        if token.challenge_id in self.consumed:
            raise ApprovalUsed("approval already used")
        if self.clock.now() >= token.expires_at:
            raise ChallengeExpired("approval expired")
        self.consumed.add(token.challenge_id)
        self.log.append(("consumed", action, token.target.id))

    async def grant_by_bot(self, action: ApprovalAction,
                           target: ApprovalTarget | str) -> ApprovalToken:
        """Like ``Approvals.grant_by_bot`` (ADR 0102): only ``BOT_ACTIONS``."""
        from selfmcp_core.contracts.approvals import BOT_ACTIONS

        if action not in BOT_ACTIONS:
            raise ApprovalMismatch("this action needs a passkey or a code")
        t = ApprovalTarget.of(target)
        now = self.clock.now()
        cid = ids.challenge_id()
        self.verified.add(cid)
        self.log.append(("granted_by_bot", action, t.id))
        return ApprovalToken(challenge_id=cid, action=action, target=t, method="telegram",
                             nonce=secrets.token_bytes(NONCE_BYTES), issued_at=now,
                             expires_at=now + TOKEN_TTL, verified_by="app")

    async def approve(self, action: ApprovalAction, target: ApprovalTarget | str,
                      auth: FakeAuthenticator) -> ApprovalToken:
        """Test shortcut: challenge + the human signing it."""
        ch = await self.challenge(action, target)
        return await self.verify(ch.id, auth.sign(ch))


# ------------------------------------------------------------------ vaultd

@dataclass
class _Item:
    meta: VaultItemMeta
    fields: dict[str, str]
    core_created: bool = False  # fresh item made for an output / setup slot (ADR 0020 #19)
    trashed: bool = False


@dataclass
class FakeVaultState:
    """Shared by every role view of one fake daemon."""

    clock: Clock = system_clock
    password: str | None = None
    recovery: str | None = None
    unlocked_at: datetime | None = None
    last_activity: datetime | None = None
    locked_reason: LockReason | None = None
    relock_after_s: int = DEFAULT_RELOCK_S
    # real vaultd starts with this on (ADR 0096); the fake starts closed so tests of the
    # approval flow stay explicit, and full-access tests switch it on
    reveal_open: bool = False
    max_unlock_s: int = DEFAULT_MAX_UNLOCK_S
    items: dict[str, _Item] = field(default_factory=dict)
    inputs: dict[str, set[str]] = field(default_factory=dict)
    outputs: dict[str, set[str]] = field(default_factory=dict)
    bindings: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)
    passkeys: dict[str, tuple[bytes, str]] = field(default_factory=dict)  # id -> key, label
    prf: dict[str, bytes] = field(default_factory=dict)
    totp_secret: str | None = None
    used_approvals: set[str] = field(default_factory=set)
    # nonces ``approval_challenge`` handed out. Real vaultd verifies only those; the fake
    # does too when ``strict_nonces`` is on (off by default so tests can mint tokens freely).
    issued: dict[bytes, tuple[str, ApprovalTarget]] = field(default_factory=dict)
    strict_nonces: bool = False
    used_totp: set[str] = field(default_factory=set)
    calls: list[tuple[str, str]] = field(default_factory=list)  # (role, method)
    decrypts: list[tuple[str, str]] = field(default_factory=list)  # (item, field)
    available: bool = True
    scrubber: Scrubber | None = None
    server_key: bytes = field(default_factory=lambda: os.urandom(32))


def _rpc[**P, R](fn: Callable[Concatenate[FakeVault, P], Coroutine[Any, Any, R]]
                 ) -> Callable[Concatenate[FakeVault, P], Coroutine[Any, Any, R]]:
    """Role check, relock clock and the ``needs`` rule of ``RPC_METHODS`` for one method."""

    name = fn.__name__

    async def wrapper(self: FakeVault, /, *args: P.args, **kwargs: P.kwargs) -> R:
        self._enter(name)
        return await fn(self, *args, **kwargs)

    wrapper.__name__, wrapper.__doc__ = name, fn.__doc__
    return wrapper


class FakeVault:
    """``VaultClient`` over an in-memory daemon. ``as_role("worker")`` gives another peer's
    view of the same vault; ``state.available = False`` plays a dead socket."""

    def __init__(self, *, role: VaultRole = "app", clock: Clock = system_clock,
                 state: FakeVaultState | None = None, scrubber: Scrubber | None = None) -> None:
        self._role: VaultRole = role
        self.state = state or FakeVaultState(clock=clock, scrubber=scrubber)

    @classmethod
    def unlocked(cls, *, password: str = "correct horse", clock: Clock = system_clock,
                 **kw: Any) -> FakeVault:
        """An initialized, unlocked vault (most tests start here)."""
        v = cls(clock=clock, **kw)
        s = v.state
        s.password, s.recovery = password, "fake recovery phrase"
        s.unlocked_at = s.last_activity = s.clock.now()
        return v

    @property
    def role(self) -> VaultRole:
        return self._role

    def as_role(self, role: VaultRole) -> FakeVault:
        return FakeVault(role=role, state=self.state)

    # ---- policy plumbing
    def _relock(self) -> None:
        s = self.state
        if s.unlocked_at is None:
            return
        now = s.clock.now()
        idle = now - (s.last_activity or s.unlocked_at)
        if idle >= timedelta(seconds=s.relock_after_s):
            s.unlocked_at, s.locked_reason = None, "inactivity"
        elif s.max_unlock_s and now - s.unlocked_at >= timedelta(seconds=s.max_unlock_s):
            s.unlocked_at, s.locked_reason = None, "max_lifetime"

    def _enter(self, method: str) -> None:
        s = self.state
        if not s.available:
            raise VaultUnavailable("vaultd is not reachable")
        m = check_role(method, self._role)
        s.calls.append((self._role, method))
        self._relock()
        if m.needs in ("initialized", "unlocked") and s.password is None:
            raise VaultUninitialized("vault is not initialized")
        if m.needs == "unlocked" and s.unlocked_at is None:
            raise VaultLocked("vault is locked")

    def _need_class(self, cls: str) -> None:
        if cls == "personal" and self.state.unlocked_at is None:
            if self.state.password is None:
                raise VaultUninitialized("vault is not initialized")
            raise VaultLocked("vault is locked")

    def _status(self) -> VaultStatus:
        s = self.state
        state = ("uninitialized" if s.password is None
                 else "unlocked" if s.unlocked_at is not None else "locked")
        relock_at = None
        if s.unlocked_at is not None:
            relock_at = (s.last_activity or s.unlocked_at) + timedelta(seconds=s.relock_after_s)
            if s.max_unlock_s:
                relock_at = min(relock_at, s.unlocked_at + timedelta(seconds=s.max_unlock_s))
        return VaultStatus(
            state=state, unlocked_at=s.unlocked_at,  # type: ignore[arg-type]
            last_activity=s.last_activity, relock_at=relock_at,
            relock_after_s=s.relock_after_s, max_unlock_s=s.max_unlock_s,
            locked_reason=None if state == "unlocked" else s.locked_reason,
            passkeys=len(s.passkeys), prf_passkeys=len(s.prf),
            totp=s.totp_secret is not None, reveal_open=s.reveal_open)

    def _item(self, item: str) -> _Item:
        it = self.state.items.get(item)
        if it is None or it.trashed:
            raise SecretNotFound(item)
        return it

    def _approval(self, token: ApprovalToken | None, action: str,
                  target: ApprovalTarget) -> None:
        """What real vaultd does with an approval: recompute the challenge, verify the proof
        against pinned factors, single use. A token without the proof never passes."""
        s = self.state
        if token is None or token.proof is None:
            raise ApprovalRejected("approval rejected")
        if not token.covers(action, target):
            raise ApprovalMismatch("approval is for something else")
        if token.challenge_id in s.used_approvals:
            raise ApprovalUsed("approval already used")
        now = s.clock.now()
        if now >= token.expires_at:
            raise ChallengeExpired("approval expired")
        if s.strict_nonces and s.issued.get(token.nonce) != (action, target):
            raise ApprovalRejected("approval rejected")
        raw = challenge_digest(action, target, token.nonce)
        if isinstance(token.proof, PasskeyProof):
            _check_passkey(token.proof, raw, {c: k for c, (k, _) in s.passkeys.items()})
        else:
            code = token.proof.code
            ok = s.totp_secret is not None and code not in s.used_totp and code in {
                fake_totp(s.totp_secret, now, step_offset=o) for o in (-1, 0, 1)}
            if not ok:
                raise ApprovalRejected("approval rejected")
            s.used_totp.add(code)
        s.used_approvals.add(token.challenge_id)
        s.issued.pop(token.nonce, None)

    def _owner_proof(self, password: str | None, approval: ApprovalToken | None, action: str,
                     target: ApprovalTarget, *, credential: str | None = None) -> None:
        """Password, or an approval verified against the factors already pinned."""
        s = self.state
        if password is not None:
            if password != s.password:
                raise VaultBadCredentials("bad credentials")
            return
        if approval is None or not (s.passkeys or s.totp_secret):
            raise VaultBadCredentials("needs the password or an approval")
        if credential is not None and not (
                isinstance(approval.proof, PasskeyProof)
                and approval.proof.credential.get("id") == credential):
            raise ApprovalRejected("approval rejected")
        self._approval(approval, action, target)

    def _scrub(self, value: str) -> None:
        if self.state.scrubber is not None:
            self.state.scrubber.add_secret(value)

    # ---- state
    @_rpc
    async def status(self) -> VaultStatus:
        return self._status()

    @_rpc
    async def init(self, password: str) -> str:
        s = self.state
        if s.password is not None:
            raise VaultConflict("already initialized")
        s.password, s.recovery = password, "fake recovery " + secrets.token_hex(4)
        s.unlocked_at = s.last_activity = s.clock.now()
        return s.recovery

    @_rpc
    async def unlock(self, *, password: str | None = None, prf: bytes | None = None,
                     credential_id: str | None = None,
                     recovery_phrase: str | None = None) -> VaultStatus:
        s = self.state
        ok = ((password is not None and password == s.password)
              or (recovery_phrase is not None and recovery_phrase == s.recovery)
              or (prf is not None and credential_id is not None
                  and s.prf.get(credential_id) == prf))
        if not ok:
            raise VaultBadCredentials("bad credentials")
        s.unlocked_at = s.last_activity = s.clock.now()
        s.locked_reason = None
        return self._status()

    @_rpc
    async def lock(self, reason: LockReason = "manual") -> VaultStatus:
        if self.state.unlocked_at is not None:
            self.state.unlocked_at, self.state.locked_reason = None, reason
        return self._status()

    @_rpc
    async def touch(self) -> VaultStatus:
        if self.state.unlocked_at is not None:
            self.state.last_activity = self.state.clock.now()
        return self._status()

    @_rpc
    async def set_policy(self, *, relock_after_s: int | None = None,
                         max_unlock_s: int | None = None,
                         reveal_open: bool | None = None,
                         password: str | None = None,
                         approval: ApprovalToken | None = None) -> VaultStatus:
        s = self.state
        if reveal_open is True and not s.reveal_open:
            self._owner_proof(password, approval, "vault.policy", REVEAL_TARGET)
            s.reveal_open = True
            if relock_after_s is None and max_unlock_s is None:
                return self._status()
            password, approval = None, None
        elif reveal_open is False:
            s.reveal_open = False
        if relock_after_s is not None and not MIN_RELOCK_S <= relock_after_s <= MAX_RELOCK_S:
            raise VaultInvalidParams("relock_after_s out of range (1 h - 90 d)")
        if max_unlock_s not in (None, 0) and not MIN_RELOCK_S <= max_unlock_s <= MAX_RELOCK_S:
            raise VaultInvalidParams("max_unlock_s out of range (1 h - 90 d)")
        if max_unlock_s == 0 and s.max_unlock_s != 0:
            if password != s.password:
                raise VaultBadCredentials("switching the absolute limit off needs the password")
        elif policy_widens(relock_after_s, max_unlock_s, current_relock_s=s.relock_after_s,
                           current_max_s=s.max_unlock_s):
            self._owner_proof(password, approval, "vault.policy",
                              policy_target(relock_after_s, max_unlock_s))
        if relock_after_s is not None:
            s.relock_after_s = relock_after_s
        if max_unlock_s is not None:
            s.max_unlock_s = max_unlock_s
        self._relock()
        return self._status()

    @_rpc
    async def change_password(self, old: str, new: str, *,
                              drop_wraps: bool = False) -> Mapping[str, Any]:
        s = self.state
        if old != s.password:
            raise VaultBadCredentials("bad credentials")
        s.password = new
        if drop_wraps:
            s.prf.clear()
            s.recovery = None
        return {"prf_passkeys": len(s.prf), "recovery": s.recovery is not None}

    @_rpc
    async def rotate_recovery(self, password: str) -> str:
        s = self.state
        if password != s.password:
            raise VaultBadCredentials("bad credentials")
        s.recovery = " ".join(f"r{secrets.token_hex(2)}" for _ in range(24))
        self._scrub(s.recovery)
        return s.recovery

    # ---- owner factors
    @_rpc
    async def passkey_pin(self, credential_id: str, public_key: bytes, sign_count: int,
                          label: str, *, password: str | None = None,
                          approval: ApprovalToken | None = None) -> int:
        s = self.state
        if password is not None:
            if password != s.password:
                raise VaultBadCredentials("bad credentials")
        elif not s.passkeys:
            raise VaultBadCredentials("the first passkey needs the password")
        else:
            self._approval(approval, "passkey.add", ApprovalTarget(credential_id))
        s.passkeys[credential_id] = (public_key, label)
        return len(s.passkeys)

    @_rpc
    async def passkey_unpin(self, credential_id: str, *, password: str | None = None,
                            approval: ApprovalToken | None = None) -> int:
        self._owner_proof(password, approval, "passkey.remove", ApprovalTarget(credential_id))
        self.state.passkeys.pop(credential_id, None)
        self.state.prf.pop(credential_id, None)
        return len(self.state.passkeys)

    @_rpc
    async def passkey_list(self) -> list[PinnedPasskey]:
        s = self.state
        return [PinnedPasskey(c, label, c in s.prf) for c, (_, label) in s.passkeys.items()]

    @_rpc
    async def prf_enroll(self, credential_id: str, prf: bytes, *, password: str | None = None,
                         approval: ApprovalToken | None = None) -> None:
        if credential_id not in self.state.passkeys:
            raise SecretNotFound(credential_id)
        self._owner_proof(password, approval, "passkey.prf", ApprovalTarget(credential_id),
                          credential=credential_id)
        self.state.prf[credential_id] = prf

    @_rpc
    async def totp_set(self, secret: str, code: str, *, password: str | None = None,
                       approval: ApprovalToken | None = None) -> None:
        """``code``: a current code of the new secret (``fake_totp`` here)."""
        s = self.state
        self._owner_proof(password, approval, "totp.set", ApprovalTarget("totp"))
        if code not in {fake_totp(secret, s.clock.now(), step_offset=o) for o in (-1, 0, 1)}:
            raise VaultInvalidParams("the code does not belong to the new secret")
        s.totp_secret = secret

    @_rpc
    async def approval_challenge(self, action: str,
                                 target: ApprovalTarget) -> tuple[bytes, datetime]:
        nonce = secrets.token_bytes(NONCE_BYTES)
        try:
            challenge_digest(action, target, nonce)  # validates the action
        except ValueError as e:
            raise VaultInvalidParams("bad action or target") from e
        self.state.issued[nonce] = (action, target)
        return nonce, self.state.clock.now() + CHALLENGE_TTL + TOKEN_TTL

    @_rpc
    async def approval_verify(self, approval: ApprovalToken) -> Mapping[str, Any]:
        """For the app's approvals component (keys pinned here). The app passes the proof
        in the token; the factor use (nonce, TOTP code) is burned on the vault side."""
        if approval.proof is None:
            raise ApprovalRejected("approval rejected")
        raw = challenge_digest(approval.action, approval.target, approval.nonce)
        s = self.state
        if s.strict_nonces and s.issued.pop(approval.nonce, None) != (
                approval.action, approval.target):
            raise ApprovalRejected("approval rejected")
        if isinstance(approval.proof, PasskeyProof):
            cid = _check_passkey(approval.proof, raw, {c: k for c, (k, _) in s.passkeys.items()})
            return {"credential_id": cid}
        now = s.clock.now()
        code = approval.proof.code
        if s.totp_secret is None or code in s.used_totp or code not in {
                fake_totp(s.totp_secret, now, step_offset=o) for o in (-1, 0, 1)}:
            raise ApprovalRejected("approval rejected")
        s.used_totp.add(code)
        return {}

    # ---- items
    def _add(self, type: ItemType, cls: SecretClass, title: str, fields: Mapping[str, str], *,
             tags: Sequence[str] = (), bound: Sequence[str] = (), origin: str = "manual",
             core_created: bool = False) -> _Item:
        now = self.state.clock.now()
        meta = VaultItemMeta(id=ids.vault_item_id(), type=type, cls=cls, title=title,
                             tags=tuple(tags), bound_upstreams=tuple(bound),
                             fields=tuple(fields), origin=origin, created_at=now,
                             updated_at=now)
        it = _Item(meta, dict(fields), core_created)
        self.state.items[meta.id] = it
        for v in fields.values():
            self._scrub(v)
        return it

    @_rpc
    async def list_meta(self, *, query: str | None = None, type: ItemType | None = None,
                        cls: SecretClass | None = None,
                        upstream_id: str | None = None,
                        trashed: bool = False) -> list[VaultItemMeta]:
        out = []
        for it in self.state.items.values():
            m = it.meta
            if it.trashed != trashed or (type and m.type != type) or (cls and m.cls != cls):
                continue
            if upstream_id and upstream_id not in m.bound_upstreams:
                continue
            if query and query.lower() not in (m.title + " " + " ".join(m.tags)).lower():
                continue
            out.append(m)
        return out

    @_rpc
    async def add_item(self, type: ItemType, cls: SecretClass, title: str,
                       fields: Mapping[str, str], *, tags: Sequence[str] = (),
                       bound_upstreams: Sequence[str] = ()) -> VaultItemMeta:
        self._need_class(cls)
        return self._add(type, cls, title, fields, tags=tags, bound=bound_upstreams).meta

    @_rpc
    async def update_item(self, item: str, version: int, *, title: str | None = None,
                          tags: Sequence[str] | None = None,
                          fields: Mapping[str, str] | None = None,
                          bound_upstreams: Sequence[str] | None = None,
                          merge: bool = False,
                          remove_fields: Sequence[str] = ()) -> VaultItemMeta:
        it = self._item(item)
        if merge or remove_fields:
            base = {**it.fields, **(fields or {})} if merge else dict(
                fields if fields is not None else it.fields)
            fields = {k: v for k, v in base.items() if k not in set(remove_fields)}
            if not fields:
                raise VaultInvalidParams("fields must be a non-empty object")
        self._need_class(it.meta.cls)
        if it.core_created:
            raise SecretNotAllowed("core-created slot items are not edited by hand")
        if it.meta.version != version:
            raise VaultConflict("item changed")
        if fields is not None:
            it.fields = dict(fields)
            for v in fields.values():
                self._scrub(v)
        it.meta = dataclasses.replace(
            it.meta, title=title if title is not None else it.meta.title,
            tags=tuple(tags) if tags is not None else it.meta.tags,
            bound_upstreams=(tuple(bound_upstreams) if bound_upstreams is not None
                             else it.meta.bound_upstreams),
            fields=tuple(it.fields), version=version + 1, updated_at=self.state.clock.now())
        return it.meta

    @_rpc
    async def trash_item(self, item: str) -> None:
        it = self._item(item)
        self._need_class(it.meta.cls)
        it.trashed = True
        it.meta = dataclasses.replace(it.meta, trashed_at=self.state.clock.now())

    @_rpc
    async def restore_item(self, item: str) -> VaultItemMeta:
        it = self.state.items.get(item)
        if it is None or not it.trashed:
            raise SecretNotFound(item)
        self._need_class(it.meta.cls)
        it.trashed = False
        it.meta = dataclasses.replace(it.meta, trashed_at=None)
        return it.meta

    @_rpc
    async def decrypt_for_reveal(self, item: str, field: str,
                                 approval: ApprovalToken | None) -> str:
        it = self._item(item)
        self._need_class(it.meta.cls)
        if approval is not None or not self.state.reveal_open:
            self._approval(approval, "vault.reveal", ApprovalTarget(
                item, field, approval.target.draft_id if approval else None))
        if field not in it.fields:
            raise SecretNotFound(f"{item}#{field}")
        self.state.decrypts.append((item, field))
        return it.fields[field]

    @_rpc
    async def totp_code(self, item: str, approval: ApprovalToken | None) -> TotpCode:
        it = self._item(item)
        self._need_class(it.meta.cls)
        if approval is not None or not self.state.reveal_open:
            self._approval(approval, "vault.totp", ApprovalTarget(item))
        if it.meta.type != "totp" or "seed" not in it.fields:
            raise SecretNotFound(item)
        now = self.state.clock.now()
        self.state.decrypts.append((item, "seed"))
        return TotpCode(fake_totp(it.fields["seed"], now),
                        now + timedelta(seconds=30 - int(now.timestamp()) % 30))

    # ---- connector slots
    @_rpc
    async def declare_slots(self, upstream_id: str, inputs: Sequence[str],
                            outputs: Sequence[str]) -> None:
        if set(inputs) & set(outputs):
            raise VaultInvalidParams("a slot is either input or output")
        self.state.inputs[upstream_id] = set(inputs)
        self.state.outputs[upstream_id] = set(outputs)

    @_rpc
    async def bind_slot(self, upstream_id: str, slot: str, item: str,
                        field: str | None = None, *, password: str | None = None,
                        approval: ApprovalToken | None = None) -> None:
        s = self.state
        if slot in s.outputs.get(upstream_id, ()):
            raise SecretNotAllowed("an owner item is never bound to an output slot")
        if slot not in s.inputs.get(upstream_id, ()):
            raise SecretNotAllowed(f"{slot} is not a declared slot of {upstream_id}")
        it = self._item(item)
        self._need_class(it.meta.cls)
        name = field or next(iter(it.fields), "")
        if name not in it.fields:
            raise SecretNotFound(f"{item}#{name}")
        if it.meta.cls == "personal" and not it.core_created \
                and s.bindings.get((upstream_id, slot)) != (item, name):
            self._owner_proof(password, approval, "vault.bind",
                              bind_target(upstream_id, slot, item, name))
        s.bindings[(upstream_id, slot)] = (item, name)
        bound = it.meta.bound_upstreams
        it.meta = dataclasses.replace(  # the binding is written into the item: new version
            it.meta, version=it.meta.version + 1,
            bound_upstreams=bound if upstream_id in bound else (*bound, upstream_id))

    def _fresh(self, upstream_id: str, slot: str, value: str, origin: str) -> str:
        s = self.state
        self._scrub(value)
        bound = s.bindings.get((upstream_id, slot))
        if bound is not None and s.items[bound[0]].core_created:
            it = s.items[bound[0]]
            it.fields = {"value": value}
            it.meta = dataclasses.replace(it.meta, version=it.meta.version + 1,
                                          updated_at=s.clock.now())
            return slot
        it = self._add("token", "service", f"{upstream_id}: {slot}", {"value": value},
                       bound=(upstream_id,), origin=origin, core_created=True)
        s.bindings[(upstream_id, slot)] = (it.meta.id, "value")
        return slot

    @_rpc
    async def set_slot(self, upstream_id: str, slot: str, value: str) -> str:
        if slot not in self.state.inputs.get(upstream_id, ()):
            raise SecretNotAllowed(f"{slot} is not a declared input slot of {upstream_id}")
        return self._fresh(upstream_id, slot, value, f"setup:{upstream_id}/{slot}")

    @_rpc
    async def resolve_bound(self, upstream_id: str, item: str, field: str) -> str:
        it = self._item(item)
        if it.core_created or upstream_id not in it.meta.bound_upstreams:
            raise SecretNotAllowed(f"{item} is not bound to {upstream_id}")
        self._need_class(it.meta.cls)
        if field not in it.fields:
            raise SecretNotFound(f"{item}#{field}")
        return it.fields[field]

    @_rpc
    async def resolve_slots(self, upstream_id: str,
                            refs: Mapping[str, str]) -> dict[str, str]:
        s = self.state
        declared = s.inputs.get(upstream_id, set()) | s.outputs.get(upstream_id, set())
        out: dict[str, str] = {}
        for slot, ref in refs.items():
            if slot not in declared:
                raise SecretNotAllowed(f"{slot} is not a declared slot of {upstream_id}")
            bound = s.bindings.get((upstream_id, slot))
            if bound is None:
                raise SecretNotFound(slot)
            item_id, name = bound
            if ref not in (slot, item_id, f"{item_id}#{name}"):
                raise SecretNotAllowed(f"{ref} is not bound to {upstream_id}/{slot}")
            it = self._item(item_id)
            self._need_class(it.meta.cls)
            out[slot] = it.fields[name]
        return out

    @_rpc
    async def write_output(self, upstream_id: str, slot: str, value: str) -> str:
        if slot not in self.state.outputs.get(upstream_id, ()):
            raise SecretNotAllowed(f"{slot} is not an output slot of {upstream_id}")
        return self._fresh(upstream_id, slot, value, f"output:{upstream_id}/{slot}")

    @_rpc
    async def unbind(self, upstream_id: str) -> int:
        s = self.state
        keys = [k for k in s.bindings if k[0] == upstream_id]
        for k in keys:
            item_id, _ = s.bindings.pop(k)
            it = s.items[item_id]
            if it.core_created:
                it.trashed = True  # trash, never erased
            else:
                it.meta = dataclasses.replace(it.meta, bound_upstreams=tuple(
                    u for u in it.meta.bound_upstreams if u != upstream_id))
        s.inputs.pop(upstream_id, None)
        s.outputs.pop(upstream_id, None)
        return len(keys)

    # ---- sealing (server-key class; works while locked)
    @staticmethod
    def _tag(purpose: str, aad: bytes) -> bytes:
        return b"fk1" + hashlib.sha256(purpose.encode() + b"\0" + aad).digest()[:8]

    @_rpc
    async def seal(self, purpose: SealPurpose, aad: bytes, data: bytes) -> bytes:
        return self._tag(purpose, aad) + bytes(b ^ 0x5A for b in data)

    @_rpc
    async def unseal(self, purpose: SealPurpose, aad: bytes, data: bytes) -> bytes:
        tag = self._tag(purpose, aad)
        if not data.startswith(tag):
            raise VaultError("cannot unseal")
        return bytes(b ^ 0x5A for b in data[len(tag):])

    # ---- backups (ADR 0078): not encryption, just the shapes and the rules
    @_rpc
    async def wrap_server_key(self, app_keys: Mapping[str, bytes]) -> bytes:
        import json as _json

        body = {"vault": self.state.recovery, "vaultd": self.state.server_key.hex(),
                "app": {k: v.hex() for k, v in app_keys.items()}}
        return b"fskw1" + _json.dumps(body, sort_keys=True).encode()

    @_rpc
    async def unwrap_server_key(self, wrapped: bytes) -> dict[str, bytes]:
        import json as _json

        if not wrapped.startswith(b"fskw1"):
            raise VaultInvalidParams("not a wrapped server key")
        body = _json.loads(wrapped[5:])
        if body["vault"] != self.state.recovery:
            raise VaultBadCredentials("the wrapped key belongs to another vault")
        self.state.server_key = bytes.fromhex(body["vaultd"])
        return {k: bytes.fromhex(v) for k, v in body["app"].items()}


# ------------------------------------------------------------------ inbox, taint, sessions

class FakeInbox:
    def __init__(self, *, clock: Clock = system_clock) -> None:
        self.clock = clock
        self.items: dict[str, InboxItem] = {}

    async def add(self, item: InboxItem) -> InboxItem:
        if item.dedupe_key is not None:
            for old in self.items.values():
                if old.dedupe_key == item.dedupe_key and old.status == "pending":
                    return old
        self.items[item.id] = item
        return item

    async def get(self, item_id: str) -> InboxItem | None:
        return self.items.get(item_id)

    async def list(self, *, status: InboxStatus | None = "pending",
                   kinds: Sequence[InboxKind] | None = None,
                   limit: int = 50) -> Sequence[InboxItem]:
        rows = [i for i in self.items.values()
                if (status is None or i.status == status) and (not kinds or i.kind in kinds)]
        return sorted(rows, key=lambda i: i.created_at, reverse=True)[:limit]

    async def resolve(self, item_id: str, status: InboxStatus, *, via: str,
                      expect: InboxStatus = "pending") -> bool:
        item = self.items.get(item_id)
        if item is None or item.status != expect:
            return False
        self.items[item_id] = dataclasses.replace(
            item, status=status, decided_at=self.clock.now(), decided_via=via)
        return True

    async def count_pending(self) -> int:
        return sum(1 for i in self.items.values() if i.status == "pending")


class FakeTaint:
    def __init__(self, *, clock: Clock = system_clock,
                 ttl: timedelta = timedelta(hours=1)) -> None:
        self.clock = clock
        self.ttl = ttl
        self.marks: dict[UUID, tuple[TaintReason, datetime]] = {}

    async def mark(self, connection_id: UUID, reason: TaintReason, *,
                   until: datetime | None = None) -> datetime:
        end = until or self.clock.now() + self.ttl
        old = self.marks.get(connection_id)
        if old is not None and old[1] > end:
            end = old[1]
        self.marks[connection_id] = (reason, end)
        return end

    async def tainted(self, connection_id: UUID) -> TaintReason | None:
        mark = self.marks.get(connection_id)
        return mark[0] if mark is not None and mark[1] > self.clock.now() else None

    async def clear(self, connection_id: UUID) -> None:
        self.marks.pop(connection_id, None)


class FakePanelSessions:
    def __init__(self, *, clock: Clock = system_clock) -> None:
        self.clock = clock
        self.rows: dict[bytes, PanelSession] = {}

    @staticmethod
    def _h(cookie_value: str) -> bytes:
        return hashlib.sha256(cookie_value.encode()).digest()

    async def create(self, owner_id: UUID, method: LoginMethod, *, ip: str | None = None,
                     user_agent: str | None = None) -> tuple[str, PanelSession]:
        value = secrets.token_urlsafe(32)
        now = self.clock.now()
        s = PanelSession(
            id_hash=self._h(value), owner_id=owner_id, method=method, created_at=now,
            expires_at=now + SESSION_TTL, csrf_secret=secrets.token_bytes(32),
            fresh_until=now + FRESH_TTL if method == "passkey" else None, last_seen_at=now,
            ip=ip, user_agent=user_agent)
        self.rows[s.id_hash] = s
        return value, s

    async def get(self, cookie_value: str) -> PanelSession | None:
        s = self.rows.get(self._h(cookie_value))
        return s if s is not None and s.live(self.clock.now()) else None

    async def mark_fresh(self, cookie_value: str) -> PanelSession | None:
        s = await self.get(cookie_value)
        if s is None:
            return None
        s = dataclasses.replace(s, fresh_until=self.clock.now() + FRESH_TTL)
        self.rows[s.id_hash] = s
        return s

    async def revoke(self, cookie_value: str) -> None:
        s = self.rows.get(self._h(cookie_value))
        if s is not None:
            self.rows[s.id_hash] = dataclasses.replace(s, revoked_at=self.clock.now())

    async def revoke_all(self, owner_id: UUID) -> int:
        now, n = self.clock.now(), 0
        for k, s in list(self.rows.items()):
            if s.owner_id == owner_id and s.live(now):
                self.rows[k] = dataclasses.replace(s, revoked_at=now)
                n += 1
        return n


if TYPE_CHECKING:  # mypy proves the fakes satisfy the contracts (tests are not type-checked)
    from selfmcp_core.contracts.approvals import ApprovalService
    from selfmcp_core.contracts.connectors import SecretSink
    from selfmcp_core.contracts.inbox import Inbox, TaintTracker
    from selfmcp_core.contracts.panel import PanelSessions
    from selfmcp_core.contracts.secrets import SecretResolver
    from selfmcp_core.contracts.vault import VaultClient
    from selfmcp_core.vault_secrets import VaultSecrets

    _approvals: ApprovalService = FakeApprovals()
    _vault: VaultClient = FakeVault()
    _inbox: Inbox = FakeInbox()
    _taint: TaintTracker = FakeTaint()
    _sessions: PanelSessions = FakePanelSessions()
    _resolver: SecretResolver = VaultSecrets(_vault)
    _sink: SecretSink = VaultSecrets(_vault)

__all__ = [
    "FakeApprovals", "FakeAuthenticator", "FakeInbox", "FakePanelSessions", "FakeTaint",
    "FakeVault", "FakeVaultState", "fake_totp",
]

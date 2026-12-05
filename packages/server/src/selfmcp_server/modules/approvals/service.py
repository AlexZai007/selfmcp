"""``Approvals``: the app's ``ApprovalService`` (ARCH §7.1, ADR 0040, ADR 0045).

``challenge`` -> the page collects a passkey assertion or a TOTP code -> ``verify`` ->
``ApprovalToken`` -> the acting module calls ``consume`` right before it acts. Nothing in
here can be satisfied without a human factor: there is no "approved" flag to set, only a
proof to verify. For ``VAULT_VERIFIED_ACTIONS`` the proof is pre-checked and relayed inside
the token; vaultd verifies it again and is the one that consumes it.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Protocol

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import (
    CHALLENGE_TTL,
    NONCE_BYTES,
    TOKEN_TTL,
    VAULT_VERIFIED_ACTIONS,
    ApprovalAction,
    ApprovalError,
    ApprovalMethod,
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
from selfmcp_core.contracts.vault import VaultClient, VaultUninitialized
from selfmcp_server.auth.passkeys import PasskeyError, Passkeys
from selfmcp_server.auth.ratelimit import Lockout, SlidingWindow
from selfmcp_server.modules.approvals.network import rate_key
from selfmcp_server.modules.approvals.store import ApprovalRec, ApprovalStore

log = logging.getLogger(__name__)
MAX_PROOF_FAILURES = 5  # per challenge (ADR 0040 #1)
_TOTP_KEY = "totp"


class _Unavailable(Exception):
    """vaultd could not be asked: refuse, but do not count a wrong proof."""


class TotpChecker(Protocol):
    """The owner's TOTP factor. ``burn=True`` claims the time step (replay guard)."""

    async def available(self) -> bool: ...
    async def check(self, code: str, *, burn: bool) -> bool: ...


Audit = Callable[[str, bool, str], Awaitable[None]]  # (event, ok, detail)
OwnerId = Callable[[], Awaitable[uuid.UUID | None]]
Ip = Callable[[], str | None]


class Approvals:
    def __init__(self, store: ApprovalStore, passkeys: Passkeys, *, owner_id: OwnerId,
                 totp: TotpChecker | None = None, clock: Clock = system_clock,
                 vault: Callable[[], VaultClient | None] | None = None,
                 audit: Audit | None = None, client_ip: Ip | None = None,
                 verify_per_ip_per_min: int = 20, challenge_per_ip_per_min: int = 60,
                 vault_totp: bool = False) -> None:
        self.store, self.passkeys, self.clock = store, passkeys, clock
        self._owner_id, self._totp = owner_id, totp
        self._vault = vault or (lambda: None)
        self._audit, self._ip = audit, client_ip or (lambda: None)
        # vaultd checks a code against its own copy of the TOTP secret (ARCH §6.4). Codes
        # are offered for vault actions only once vaultd holds one (the panel's Security
        # screen copies it with ``totp_set``, ADR 0095) or when forced on by the setting;
        # otherwise they would be offered and could never verify.
        self._vault_totp = vault_totp
        self._verify_rate = SlidingWindow(verify_per_ip_per_min, 60, clock)
        self._challenge_rate = SlidingWindow(challenge_per_ip_per_min, 60, clock)
        # wrong TOTP codes across all challenges: a new page load must not reset the count
        self._totp_lock = Lockout(MAX_PROOF_FAILURES, 60.0, 900.0, clock)
        self._totp_mutex = asyncio.Lock()

    async def _log(self, event: str, ok: bool, rec_or_action: ApprovalRec | str,
                   target: str = "") -> None:
        if self._audit is None:
            return
        action = rec_or_action if isinstance(rec_or_action, str) else rec_or_action.action
        tid = target or (rec_or_action.target if isinstance(rec_or_action, ApprovalRec) else "")
        try:
            await self._audit(f"approval.{event}", ok, f"{action} {tid}"[:200])
        except Exception:  # bookkeeping never fails an approval
            log.warning("approval audit failed", exc_info=True)

    async def vault_totp_on(self) -> bool:
        """Does vaultd accept a typed code for its actions (it holds a TOTP secret)?"""
        if self._vault_totp:
            return True
        vault = self._vault()
        if vault is None:
            return False
        try:
            return bool(getattr(await vault.status(), "totp", False))
        except Exception:  # vaultd not answering: offer only what it can verify later
            return False

    async def methods(self) -> tuple[ApprovalMethod, ...]:
        owner = await self._owner_id()
        out: list[ApprovalMethod] = []
        if owner is not None and await self.passkeys.list(owner):
            out.append("passkey")
        if self._totp is not None and await self._totp.available():
            out.append("totp")
        return tuple(out)

    # ---- ApprovalService
    async def challenge(self, action: ApprovalAction,
                        target: ApprovalTarget | str) -> Challenge:
        t = ApprovalTarget.of(target)
        ip = self._ip()
        key = rate_key(ip)
        if key and not self._challenge_rate.hit(key):
            raise ApprovalRateLimited("too many attempts")
        now = self.clock.now()
        challenge_digest(action, t, b"")  # validates the action before anything is asked
        nonce = await self._nonce(action, t)
        raw = challenge_digest(action, t, nonce)
        methods = await self.methods()
        if action in VAULT_VERIFIED_ACTIONS and "totp" in methods \
                and not await self.vault_totp_on():
            methods = tuple(m for m in methods if m != "totp")
        owner = await self._owner_id()
        public_key = (await self.passkeys.assertion_options(raw, owner)
                      if "passkey" in methods else None)
        ch = Challenge(id=ids.challenge_id(), action=action, target=t, nonce=nonce,
                       created_at=now, expires_at=now + CHALLENGE_TTL, methods=methods,
                       public_key=public_key)
        await self.store.insert(ApprovalRec(
            id=ch.id, action=action, target=t.id, field=t.field, draft_id=t.draft_id,
            nonce=nonce, challenge=raw, methods=tuple(methods), created_at=now,
            expires_at=ch.expires_at, ip=ip))
        return ch

    async def _nonce(self, action: ApprovalAction, target: ApprovalTarget) -> bytes:
        """vaultd issues the nonce of every challenge it will be asked to verify (ADR 0048
        #3): it accepts only nonces it handed out for exactly this action and target. No
        vault client: the app is the only verifier and draws the nonce itself. vaultd not
        answering: a vault action cannot be approved at all; any other challenge gets a
        local nonce and then fails closed at the pin check once vaultd is back."""
        vault = self._vault()
        if vault is None:
            return secrets.token_bytes(NONCE_BYTES)
        try:
            nonce, _ = await vault.approval_challenge(action, target)
        except Exception as exc:
            log.warning("vaultd issued no approval nonce",
                        extra={"fields": {"error": type(exc).__name__}})
            if action in VAULT_VERIFIED_ACTIONS:
                raise ApprovalError("the vault service did not answer") from None
            return secrets.token_bytes(NONCE_BYTES)
        return nonce

    async def _reject(self, rec: ApprovalRec) -> ApprovalRejected:
        # the wrong proof is already counted: ``verify`` reserved the attempt up front
        await self._log("rejected", False, rec)
        return ApprovalRejected("approval rejected")

    async def verify(self, challenge_id: str, proof: ApprovalProof) -> ApprovalToken:
        rec = await self.store.get(challenge_id)
        if rec is None:
            raise ChallengeNotFound("unknown challenge")
        now = self.clock.now()
        if rec.verified_at is not None:
            raise ApprovalUsed("challenge already used")
        if now >= rec.expires_at:
            raise ChallengeExpired("challenge expired")
        key = rate_key(self._ip())
        if key and not self._verify_rate.hit(key):
            raise ApprovalRateLimited("too many attempts")
        # Reserve the attempt before anything is checked (compare-and-set in the store):
        # parallel requests cannot all read "4 failures" and then all be checked. A wrong
        # proof keeps its reservation; everything else gives it back.
        if not await self.store.attempt(rec.id, now=now, max_failures=MAX_PROOF_FAILURES):
            raise ApprovalRateLimited("too many attempts")
        try:
            token = await self._check(rec, proof, now)
        except ApprovalRejected:
            raise
        except _Unavailable:
            await self.store.release(rec.id)
            raise ApprovalRejected("approval rejected") from None
        except BaseException:  # locked out, already used, cancelled, store trouble
            await self.store.release(rec.id)
            raise
        await self.store.release(rec.id)
        return token

    async def _check_totp(self, rec: ApprovalRec, code: str, *, burn: bool) -> None:
        """One code at a time in this process: the lockout is read, the code checked and
        the failure recorded as one step, so N parallel guesses are N serial guesses and
        the fifth wrong one closes the door on the rest (ADR 0045 #11)."""
        async with self._totp_mutex:
            if self._totp_lock.retry_after(_TOTP_KEY) > 0:
                raise ApprovalRateLimited("too many attempts")
            live = await self.store.get(rec.id)
            if live is None or live.verified_at is not None:
                raise ApprovalUsed("challenge already used")  # decided while we waited
            if ("totp" not in rec.methods or self._totp is None
                    or not await self._totp.check(code, burn=burn)):
                self._totp_lock.failure(_TOTP_KEY)
                raise await self._reject(rec)
            self._totp_lock.success(_TOTP_KEY)

    async def _check(self, rec: ApprovalRec, proof: ApprovalProof,
                     now: datetime) -> ApprovalToken:
        target = ApprovalTarget(rec.target, rec.field, rec.draft_id)
        raw = challenge_digest(rec.action, target, rec.nonce)
        if not hmac.compare_digest(raw, rec.challenge):
            raise await self._reject(rec)
        vault_side = rec.action in VAULT_VERIFIED_ACTIONS
        cid: bytes | None = None
        if isinstance(proof, PasskeyProof):
            if "passkey" not in rec.methods:
                raise await self._reject(rec)
            try:
                got = await self.passkeys.verify_assertion(proof.credential, raw)
            except PasskeyError:
                raise await self._reject(rec) from None
            cid = got.passkey.credential_id
        elif isinstance(proof, TotpProof):
            await self._check_totp(rec, proof.code, burn=not vault_side)
        else:
            raise await self._reject(rec)
        token = ApprovalToken(
            challenge_id=rec.id, action=rec.action,  # type: ignore[arg-type]
            target=target, method=proof.method, nonce=rec.nonce, issued_at=now,
            expires_at=now + TOKEN_TTL, verified_by="vaultd" if vault_side else "app",
            credential_id=b64url(cid) if cid is not None else None,
            proof=proof)
        if isinstance(proof, PasskeyProof) and not vault_side:
            await self._pin_check(rec, token)
        # +1: this request's own reservation is still counted
        if not await self.store.verify(rec.id, now=now, max_failures=MAX_PROOF_FAILURES + 1,
                                       method=proof.method, credential_id=cid):
            raise ApprovalUsed("challenge already used")
        await self._log("verified", True, rec)
        if vault_side:
            return token
        return ApprovalToken(
            challenge_id=token.challenge_id, action=token.action, target=token.target,
            method=token.method, nonce=token.nonce, issued_at=token.issued_at,
            expires_at=token.expires_at, verified_by="app",
            credential_id=token.credential_id, proof=None)

    async def _pin_check(self, rec: ApprovalRec, token: ApprovalToken) -> None:
        """The key must be one vaultd pinned (ARCH §7.1): a row added to the ``passkey``
        table behind the app's back approves nothing. No vault, or a vault that was never
        initialized, has no pins to compare with."""
        vault = self._vault()
        if vault is None:
            return
        try:
            await vault.approval_verify(token)
        except VaultUninitialized:
            return
        except ApprovalError:
            raise await self._reject(rec) from None
        except Exception:  # vaultd down: fail closed, without counting a wrong proof
            await self._log("unavailable", False, rec)
            raise _Unavailable from None

    async def grant_by_bot(self, action: ApprovalAction,
                           target: ApprovalTarget | str) -> ApprovalToken:
        """A token for one (action, target) the owner decided with a signed button in his
        bound Telegram chat (ADR 0102). The owner bot has already checked the signature,
        the chat, the expiry, single use and that the owner chose "Telegram is enough" for
        this class of action. Only ``BOT_ACTIONS``; the token is single use and is consumed
        like any other. Vault reveals never reach vaultd with it (the vault module asks
        vaultd without a proof, which answers only while ``reveal_open`` is on)."""
        from selfmcp_core.contracts.approvals import BOT_ACTIONS

        if action not in BOT_ACTIONS:
            raise ApprovalMismatch("this action needs a passkey or a code")
        t = ApprovalTarget.of(target)
        now = self.clock.now()
        nonce = secrets.token_bytes(NONCE_BYTES)
        rec = ApprovalRec(
            id=ids.challenge_id(), action=action, target=t.id, field=t.field,
            draft_id=t.draft_id, nonce=nonce, challenge=challenge_digest(action, t, nonce),
            methods=("telegram",), created_at=now, expires_at=now + CHALLENGE_TTL, ip=None)
        await self.store.insert(rec)
        if not await self.store.verify(rec.id, now=now, max_failures=MAX_PROOF_FAILURES,
                                       method="telegram", credential_id=None):
            raise ApprovalUsed("challenge already used")
        await self._log("verified", True, rec, t.id)
        return ApprovalToken(challenge_id=rec.id, action=action, target=t,
                             method="telegram", nonce=nonce, issued_at=now,
                             expires_at=now + TOKEN_TTL, verified_by="app")

    async def consume(self, token: ApprovalToken, action: ApprovalAction,
                      target: ApprovalTarget | str) -> None:
        t = ApprovalTarget.of(target)
        rec = await self.store.get(token.challenge_id)
        if (not token.covers(action, t) or rec is None or rec.verified_at is None
                or rec.action != action
                or ApprovalTarget(rec.target, rec.field, rec.draft_id) != t
                or not hmac.compare_digest(rec.nonce, token.nonce)):
            raise ApprovalMismatch("approval is for something else")
        if action in VAULT_VERIFIED_ACTIONS:
            raise ApprovalMismatch("vault approvals are consumed by vaultd")
        if rec.used_at is not None:
            raise ApprovalUsed("approval already used")
        now = self.clock.now()
        if now >= rec.verified_at + TOKEN_TTL:
            raise ChallengeExpired("approval expired")
        if not await self.store.use(rec.id, now=now, verified_after=now - TOKEN_TTL):
            raise ApprovalUsed("approval already used")
        await self._log("consumed", True, rec)

    async def gc(self) -> int:
        """Drop challenges that expired more than a day ago."""
        from datetime import timedelta

        return await self.store.gc(self.clock.now() - timedelta(days=1))

"""Owner factors pinned inside vaultd (ARCH §6.4, §7.1): passkey public keys, PRF wraps of
VK and the approval TOTP secret, plus the verification of an approval token against them.

The pins are sealed under the server-key class, so they verify approvals while the personal
class is locked and a changed ``passkey`` row in the app's table can never add a key.
"""

from __future__ import annotations

import hmac
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from selfmcp_core.contracts.approvals import (
    CHALLENGE_TTL,
    NONCE_BYTES,
    TOKEN_TTL,
    ApprovalMismatch,
    ApprovalRateLimited,
    ApprovalRejected,
    ApprovalTarget,
    ApprovalToken,
    ApprovalUsed,
    ChallengeExpired,
    PasskeyProof,
    TotpProof,
    b64url,
    b64url_decode,
    challenge_digest,
)
from selfmcp_vaultd.crypto import digest_id

MAX_USED = 1000  # remembered approval digests (FIFO); only for a clearer error on a replay
MAX_PENDING = 512  # issued, unused challenges kept in memory (oldest dropped first)
MAX_PROOF_FAILURES = 5  # per challenge id
CLOCK_SKEW = timedelta(seconds=30)
TOTP_LOCKOUT = timedelta(minutes=15)
MAX_TOKEN_AGE = CHALLENGE_TTL + TOKEN_TTL + CLOCK_SKEW


@dataclass
class Pin:
    public_key: bytes  # COSE
    sign_count: int
    label: str
    prf_salt: bytes | None = None
    prf_wrapped_vk: bytes | None = None


@dataclass
class Factors:
    passkeys: dict[str, Pin] = field(default_factory=dict)  # credential id (b64url) -> pin
    used: list[str] = field(default_factory=list)  # sha256 of consumed challenge digests
    totp_secret: str | None = None
    totp_used: list[list[Any]] = field(default_factory=list)  # [step, code]

    def pins_json(self) -> bytes:
        def opt(b: bytes | None) -> str | None:
            return None if b is None else b64url(b)

        return json.dumps({
            "passkeys": {c: {"public_key": b64url(p.public_key), "sign_count": p.sign_count,
                             "label": p.label, "prf_salt": opt(p.prf_salt),
                             "prf_wrapped_vk": opt(p.prf_wrapped_vk)}
                         for c, p in self.passkeys.items()},
            "used": self.used[-MAX_USED:]}).encode()

    def load_pins(self, raw: bytes) -> None:
        def opt(s: str | None) -> bytes | None:
            return None if s is None else b64url_decode(s)

        d = json.loads(raw)
        self.passkeys = {c: Pin(b64url_decode(p["public_key"]), int(p["sign_count"]),
                                str(p["label"]), opt(p.get("prf_salt")),
                                opt(p.get("prf_wrapped_vk")))
                         for c, p in d.get("passkeys", {}).items()}
        self.used = list(d.get("used", []))

    def totp_json(self) -> bytes:
        return json.dumps({"secret": self.totp_secret, "used": self.totp_used[-8:]}).encode()

    def load_totp(self, raw: bytes) -> None:
        d = json.loads(raw)
        self.totp_secret, self.totp_used = d.get("secret"), list(d.get("used", []))


@dataclass(frozen=True)
class RelyingParty:
    """What an assertion must have been made for: the hub's own origin(s)."""

    rp_id: str = "localhost"
    origins: tuple[str, ...] = ("http://localhost",)


@dataclass(frozen=True)
class Verified:
    token: ApprovalToken
    digest_key: str
    credential_id: str | None = None
    sign_count: int | None = None
    totp_step: int | None = None


def normalize_totp_secret(secret: str) -> str:
    """Base32 secret of a TOTP seed given bare or as an ``otpauth://`` URI. ValueError if bad."""
    import pyotp

    s = secret.strip()
    if s.lower().startswith("otpauth://"):
        s = pyotp.parse_uri(s).secret
    s = s.replace(" ", "").replace("-", "").upper()
    if len(s) < 16:
        raise ValueError("TOTP secret too short")
    pyotp.TOTP(s).now()  # raises on bad base32
    return s


class ApprovalVerifier:
    """Recompute the challenge, check action and target, verify the proof against the pins.

    Only a nonce this process issued (``issue``) for exactly that action and target, not yet
    used and not past the deadline vaultd itself set, is accepted: the times an approval
    token carries come from the app and are advisory. Issued nonces live in memory, so a
    restart voids every approval in flight and an old assertion can never be replayed.

    ``verify`` changes nothing; the engine calls ``commit`` once the guarded operation is
    certain to run, which burns the challenge (and the TOTP code) for good.
    """

    def __init__(self, factors: Factors, rp: RelyingParty) -> None:
        self.factors, self.rp = factors, rp
        self._pending: dict[bytes, tuple[bytes, datetime]] = {}  # nonce -> digest, deadline
        self._failures: dict[str, int] = {}
        # TOTP is six digits: wrong codes are counted across all challenges (an app that
        # mints a new challenge id per guess gains nothing) and lock the method out for
        # 15 min, doubling up to a day, until a right code resets it.
        self._totp_bad = 0
        self._totp_lockouts = 0
        self._totp_locked_until: datetime | None = None

    def issue(self, action: str, target: ApprovalTarget, now: datetime) -> tuple[bytes, datetime]:
        """A fresh nonce for one (action, target) and the moment it stops being accepted."""
        digest_of = challenge_digest  # raises ValueError for an unknown action
        for n in [n for n, (_, until) in self._pending.items() if now >= until]:
            del self._pending[n]
        while len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]
        nonce = os.urandom(NONCE_BYTES)
        deadline = now + CHALLENGE_TTL + TOKEN_TTL
        self._pending[nonce] = (digest_of(action, target, nonce), deadline)
        return nonce, deadline

    def verify(self, wire: Any, action: str, target: ApprovalTarget, now: datetime, *,
               match_target: bool = True) -> Verified:
        try:
            token = ApprovalToken.from_wire(wire)
            if token.expires_at.tzinfo is None or token.issued_at.tzinfo is None:
                raise ValueError("naive time")
        except Exception as e:
            raise ApprovalRejected("approval rejected") from e
        if token.proof is None:  # the app's word alone is never enough
            raise ApprovalRejected("approval rejected")
        if match_target:
            target = ApprovalTarget(target.id, target.field, token.target.draft_id)
            if not token.covers(action, target):
                raise ApprovalMismatch("approval is for something else")
        else:
            action, target = token.action, token.target
        if now >= token.expires_at or token.issued_at - CLOCK_SKEW > now \
                or token.expires_at - token.issued_at > MAX_TOKEN_AGE:
            raise ChallengeExpired("approval expired")
        digest = challenge_digest(action, target, token.nonce)
        key = digest_id(digest)
        if key in self.factors.used:
            raise ApprovalUsed("approval already used")
        issued = self._pending.get(token.nonce)
        if issued is None or not hmac.compare_digest(issued[0], digest):
            raise ApprovalRejected("approval rejected")  # not a challenge vaultd issued
        if now >= issued[1]:
            self._pending.pop(token.nonce, None)
            raise ChallengeExpired("approval expired")
        if self._failures.get(token.challenge_id, 0) >= MAX_PROOF_FAILURES:
            raise ApprovalRateLimited("too many attempts")
        try:
            if isinstance(token.proof, PasskeyProof):
                cid, count = self._passkey(token.proof, digest)
                return Verified(token, key, cid, count)
            if isinstance(token.proof, TotpProof):
                return Verified(token, key, totp_step=self._totp(token.proof.code, now))
            raise ApprovalRejected("approval rejected")
        except ApprovalRejected:
            if len(self._failures) > 4096:
                self._failures.clear()
            self._failures[token.challenge_id] = self._failures.get(token.challenge_id, 0) + 1
            raise

    def _passkey(self, proof: PasskeyProof, digest: bytes) -> tuple[str, int]:
        cred = proof.credential
        cid = cred.get("id") if isinstance(cred, dict) else None
        pin = self.factors.passkeys.get(cid) if isinstance(cid, str) else None
        if pin is None or not isinstance(cid, str):
            raise ApprovalRejected("approval rejected")
        import webauthn

        try:
            ok = webauthn.verify_authentication_response(
                credential=dict(cred), expected_challenge=digest, expected_rp_id=self.rp.rp_id,
                expected_origin=list(self.rp.origins), credential_public_key=pin.public_key,
                credential_current_sign_count=pin.sign_count, require_user_verification=True)
        except Exception as e:
            raise ApprovalRejected("approval rejected") from e
        if not ok.user_verified:
            raise ApprovalRejected("approval rejected")
        return cid, int(ok.new_sign_count)

    def _totp(self, code: str, now: datetime) -> int:
        import pyotp

        secret = self.factors.totp_secret
        code = code.strip().replace(" ", "")
        if secret is None or not (code.isdigit() and len(code) == 6):
            raise ApprovalRejected("approval rejected")
        if self._totp_locked_until is not None and now < self._totp_locked_until:
            raise ApprovalRateLimited("too many attempts")
        totp, step = pyotp.TOTP(secret), int(now.timestamp()) // 30
        for s in (step - 1, step, step + 1):
            if hmac.compare_digest(totp.at(s * 30), code):
                if [s, code] in self.factors.totp_used:
                    break
                self._totp_bad = self._totp_lockouts = 0
                return s
        self._totp_bad += 1
        if self._totp_bad >= MAX_PROOF_FAILURES:
            self._totp_bad = 0
            self._totp_locked_until = now + min(
                TOTP_LOCKOUT * 2 ** self._totp_lockouts, timedelta(days=1))
            self._totp_lockouts += 1
        raise ApprovalRejected("approval rejected")

    def commit(self, v: Verified) -> None:
        f = self.factors
        self._pending.pop(v.token.nonce, None)
        f.used.append(v.digest_key)
        del f.used[:-MAX_USED]
        if v.credential_id in f.passkeys and v.sign_count is not None:
            f.passkeys[v.credential_id].sign_count = v.sign_count
        if v.totp_step is not None and isinstance(v.token.proof, TotpProof):
            f.totp_used.append([v.totp_step, v.token.proof.code.strip().replace(" ", "")])
            del f.totp_used[:-8]
        self._failures.pop(v.token.challenge_id, None)

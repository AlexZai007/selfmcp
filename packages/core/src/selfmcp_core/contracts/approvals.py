"""Approvals: the human-only factor (PLAN M3 Interfaces, ARCH §6.4, §7.1, ADR 0040).

An approval is a WebAuthn assertion with user verification, or a TOTP code typed on the
approve page. Flow: ``challenge(action, target)`` -> the page collects a proof ->
``verify(challenge_id, proof)`` -> ``ApprovalToken`` -> the acting module calls
``consume(token, action, target)`` right before it acts (single use).

For ``VAULT_VERIFIED_ACTIONS`` the app is not the authority: the token carries the raw
proof and vaultd verifies it against the keys it pinned (``decrypt_for_reveal``,
``totp_code``). Nothing here is reachable from a tool call, a notify sink or an event.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol, get_args

ApprovalAction = Literal[
    "draft.approve",        # send a draft (outbox)
    "connector.install",    # first install of a reviewed connector / instance
    "connector.update",     # update proposal (new digest, manifest or permission diff)
    "egress.widen",         # more hosts / CIDRs for an instance
    "notify.enable",        # make an instance a notify sink (or turn previews on)
    "device.register",      # new device record
    "inbox.answer",         # answer an upstream question from a model-reachable page
    "vault.reveal",         # decrypt one field for the owner (vaultd verifies)
    "vault.totp",           # compute a TOTP code from a stored seed (vaultd verifies)
    "passkey.add",          # pin another passkey (vaultd verifies: it owns the pins)
    "passkey.remove",       # unpin a passkey (vaultd verifies)
    "passkey.prf",          # let a pinned passkey unlock the vault (vaultd verifies)
    "totp.set",             # replace the approval TOTP secret (vaultd verifies)
    "vault.bind",           # bind a personal item to a connector input slot (vaultd verifies)
    "vault.policy",         # keep the vault unlocked for longer (vaultd verifies, ADR 0051)
    "connection.widen",     # scopes / upstream allow-list / effects of a connection
    "connections.revoke_all",
    "export",
    "fed.invite",
    "fed.approve",
    # M4 (ADR 0050)
    "connector.build",      # Dockerfile build with rootless BuildKit (never for ai sources)
    "registry.allow",       # pull from a third-party OCI registry
    # ADR 0096
    "connector.remove",     # stop and remove an installed connector instance
    "vault.edit",           # change a vault item's values (the app verifies)
    "vault.delete",         # move a vault item to the vault trash (the app verifies)
    "notes.delete",         # delete a note when the owner set deletes to "ask"
    "permissions.lower",    # less protection in the owner's permission settings
]
ACTIONS: frozenset[str] = frozenset(get_args(ApprovalAction))
# vaultd, not the app, verifies the proof for these (ARCH §6.4). The app only relays it.
VAULT_VERIFIED_ACTIONS: frozenset[str] = frozenset({
    "vault.reveal", "vault.totp", "vault.bind", "vault.policy", "passkey.add", "passkey.remove",
    "passkey.prf", "totp.set"})

# "telegram" (ADR 0102): the owner pressed a signed button in his own bound bot chat. Not
# a human factor: the app grants it only for ``BOT_ACTIONS`` and only where the owner
# chose "Telegram is enough" for that class of action.
ApprovalMethod = Literal["passkey", "totp", "telegram"]
# What an owner bot may ever decide (ADR 0102). Everything else (passkeys, TOTP, vault
# policy and binding, wider access, exports, federation, devices) needs a real factor.
BOT_ACTIONS: frozenset[str] = frozenset({
    "draft.approve", "connector.install", "connector.update", "egress.widen",
    "connector.remove", "notes.delete", "vault.reveal", "vault.totp", "vault.edit",
    "vault.delete", "permissions.lower"})
Verifier = Literal["app", "vaultd"]

CHALLENGE_TTL = timedelta(minutes=5)
TOKEN_TTL = timedelta(seconds=60)  # verify -> consume; the page acts immediately
NONCE_BYTES = 32
_DOMAIN = b"selfmcp-approval-v1"


class ApprovalError(Exception):
    code = "approval_error"


class ChallengeNotFound(ApprovalError):
    code = "challenge_not_found"


class ChallengeExpired(ApprovalError):
    code = "challenge_expired"


class ApprovalRejected(ApprovalError):
    """The proof did not verify (bad assertion, unknown credential, wrong code, no UV)."""

    code = "approval_rejected"


class ApprovalUsed(ApprovalError):
    """Challenge already verified or token already consumed: every approval is single use."""

    code = "approval_used"


class ApprovalMismatch(ApprovalError):
    """A token for one (action, target) was offered for another."""

    code = "approval_mismatch"


class ApprovalRateLimited(ApprovalError):
    code = "approval_rate_limited"


@dataclass(frozen=True)
class ApprovalTarget:
    """What is being approved. ``id`` is the item / draft / connector / device id;
    ``field`` only for vault reveals; ``draft_id`` when a reveal belongs to a draft."""

    id: str
    field: str | None = None
    draft_id: str | None = None

    @classmethod
    def of(cls, target: ApprovalTarget | str) -> ApprovalTarget:
        return target if isinstance(target, ApprovalTarget) else cls(target)


def challenge_digest(action: str, target: ApprovalTarget | str, nonce: bytes) -> bytes:
    """``H(action, item, field, draft_id, nonce)`` of ARCH §6.4: the WebAuthn challenge.

    Length-prefixed, domain-separated SHA-256, so no two (action, target) pairs collide and
    the app and vaultd compute the same 32 bytes independently.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown approval action {action!r}")
    t = ApprovalTarget.of(target)
    h = hashlib.sha256(_DOMAIN)
    for part in (action, t.id, t.field or "", t.draft_id or ""):
        raw = part.encode("utf-8")
        h.update(len(raw).to_bytes(4, "big") + raw)
    h.update(len(nonce).to_bytes(4, "big") + nonce)
    return h.digest()


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class Challenge:
    id: str  # "ch_..." (selfmcp_core.ids.new_challenge_id)
    action: ApprovalAction
    target: ApprovalTarget
    nonce: bytes = field(repr=False)
    created_at: datetime
    expires_at: datetime
    methods: tuple[ApprovalMethod, ...] = ("passkey", "totp")
    # PublicKeyCredentialRequestOptions as JSON for the page (rpId, allowCredentials,
    # userVerification="required"); ``challenge`` in it equals ``b64url(self.challenge)``.
    public_key: Mapping[str, Any] | None = None

    @property
    def challenge(self) -> bytes:
        return challenge_digest(self.action, self.target, self.nonce)


@dataclass(frozen=True)
class PasskeyProof:
    """``PublicKeyCredential`` JSON from ``navigator.credentials.get`` (id, rawId, type,
    response.{clientDataJSON, authenticatorData, signature, userHandle})."""

    credential: Mapping[str, Any] = field(repr=False)
    method: Literal["passkey"] = "passkey"


@dataclass(frozen=True)
class TotpProof:
    code: str = field(repr=False)
    method: Literal["totp"] = "totp"


ApprovalProof = PasskeyProof | TotpProof


@dataclass(frozen=True)
class ApprovalToken:
    """Proof that the owner approved exactly this (action, target). Single use."""

    challenge_id: str
    action: ApprovalAction
    target: ApprovalTarget
    method: ApprovalMethod
    nonce: bytes = field(repr=False)
    issued_at: datetime
    expires_at: datetime
    verified_by: Verifier = "app"
    credential_id: str | None = None  # b64url; passkey only
    # Kept only for VAULT_VERIFIED_ACTIONS, where vaultd checks it again; None otherwise.
    proof: ApprovalProof | None = field(default=None, repr=False)

    def covers(self, action: str, target: ApprovalTarget | str) -> bool:
        return self.action == action and self.target == ApprovalTarget.of(target)

    def to_wire(self) -> dict[str, Any]:
        """The ``approval`` parameter of vaultd RPCs (README of packages/vaultd)."""
        d: dict[str, Any] = {
            "challenge_id": self.challenge_id, "action": self.action,
            "target": {"id": self.target.id, "field": self.target.field,
                       "draft_id": self.target.draft_id},
            "method": self.method, "nonce": b64url(self.nonce),
            "issued_at": self.issued_at.isoformat(), "expires_at": self.expires_at.isoformat(),
        }
        if isinstance(self.proof, PasskeyProof):
            d["assertion"] = dict(self.proof.credential)
        elif isinstance(self.proof, TotpProof):
            d["totp"] = self.proof.code
        return d

    @classmethod
    def from_wire(cls, d: Mapping[str, Any]) -> ApprovalToken:
        t = d["target"]
        proof: ApprovalProof | None = None
        if d["method"] == "passkey" and "assertion" in d:
            proof = PasskeyProof(dict(d["assertion"]))
        elif d["method"] == "totp" and "totp" in d:
            proof = TotpProof(str(d["totp"]))
        if d["action"] not in ACTIONS:
            raise ValueError(f"unknown approval action {d['action']!r}")
        return cls(challenge_id=str(d["challenge_id"]), action=d["action"],
                   target=ApprovalTarget(str(t["id"]), t.get("field"), t.get("draft_id")),
                   method=d["method"], nonce=b64url_decode(d["nonce"]),
                   issued_at=datetime.fromisoformat(d["issued_at"]),
                   expires_at=datetime.fromisoformat(d["expires_at"]),
                   verified_by="vaultd", proof=proof)


class ApprovalService(Protocol):
    """The app's ``approvals`` component (``server/modules/approvals``).

    ``verify`` raises ``ChallengeNotFound``/``ChallengeExpired``/``ApprovalUsed``/
    ``ApprovalRejected``/``ApprovalRateLimited`` and never says which part of a proof was
    wrong. A failed proof does not burn the challenge; a verified one does. ``consume``
    raises ``ApprovalMismatch``/``ApprovalUsed``/``ChallengeExpired``; for
    ``VAULT_VERIFIED_ACTIONS`` callers hand the token to vaultd instead of calling it.
    """

    async def challenge(self, action: ApprovalAction,
                        target: ApprovalTarget | str) -> Challenge: ...
    async def verify(self, challenge_id: str, proof: ApprovalProof) -> ApprovalToken: ...
    async def consume(self, token: ApprovalToken, action: ApprovalAction,
                      target: ApprovalTarget | str) -> None: ...

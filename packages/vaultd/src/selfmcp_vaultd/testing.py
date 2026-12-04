"""Test helpers: a software passkey that produces real WebAuthn assertions, and a daemon
on a temporary socket. Used by vaultd's own tests and by other workstreams that need the
real daemon instead of ``FakeVault``. Not imported by the daemon.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import (
    NONCE_BYTES,
    TOKEN_TTL,
    ApprovalAction,
    ApprovalTarget,
    ApprovalToken,
    PasskeyProof,
    TotpProof,
    b64url,
    b64url_decode,
    challenge_digest,
)
from selfmcp_vaultd.client import VaultdClient
from selfmcp_vaultd.crypto import KdfParams
from selfmcp_vaultd.engine import Engine
from selfmcp_vaultd.factors import RelyingParty
from selfmcp_vaultd.server import PeerRole, VaultServer
from selfmcp_vaultd.store import MemoryStore, Store

FAST_KDF = KdfParams(memory_kib=64, time_cost=1)  # tests only: never a real vault
TEST_RP = RelyingParty("hub.test", ("https://hub.test",))


@dataclass
class SoftPasskey:
    """A P-256 passkey in software. ``assertion(challenge)`` is what a browser returns from
    ``navigator.credentials.get``; ``uv=False`` plays a touch without user verification."""

    rp: RelyingParty = TEST_RP
    label: str = "Soft passkey"
    credential_id: str = field(default_factory=lambda: b64url(os.urandom(16)))
    sign_count: int = 0
    counter: bool = True  # False: an authenticator that always reports 0, like many do
    # Where approval nonces come from: vaultd verifies only nonces it issued. Set it to
    # ``nonces(engine)``; without it ``approve`` makes up a nonce vaultd will refuse.
    issuer: Callable[[str, ApprovalTarget], bytes] | None = field(default=None, repr=False)
    _key: Any = field(default=None, repr=False)
    _prf_seed: bytes = field(default_factory=lambda: os.urandom(32), repr=False)

    def __post_init__(self) -> None:
        from cryptography.hazmat.primitives.asymmetric import ec

        if self._key is None:
            self._key = ec.generate_private_key(ec.SECP256R1())

    @property
    def public_key(self) -> bytes:
        """COSE EC2 / ES256 public key, as a registration would hand it to the server."""
        import cbor2

        n = self._key.public_key().public_numbers()
        return bytes(cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"),
                                  -3: n.y.to_bytes(32, "big")}))

    def prf(self, salt: bytes = b"selfmcp-vault-unlock") -> bytes:
        return hmac.new(self._prf_seed, salt, hashlib.sha256).digest()

    def assertion(self, challenge: bytes, *, uv: bool = True,
                  origin: str | None = None) -> dict[str, Any]:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec

        if self.counter:
            self.sign_count += 1
        client = json.dumps({"type": "webauthn.get", "challenge": b64url(challenge),
                             "origin": origin or self.rp.origins[0],
                             "crossOrigin": False}).encode()
        auth = (hashlib.sha256(self.rp.rp_id.encode()).digest()
                + bytes([0x01 | (0x04 if uv else 0)]) + self.sign_count.to_bytes(4, "big"))
        sig = self._key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": self.credential_id, "rawId": self.credential_id, "type": "public-key",
                "response": {"clientDataJSON": b64url(client), "authenticatorData": b64url(auth),
                             "signature": b64url(sig)},
                "clientExtensionResults": {}}

    def approve(self, action: ApprovalAction, target: ApprovalTarget | str, *,
                clock: Clock = system_clock, uv: bool = True, origin: str | None = None,
                nonce: bytes | None = None) -> ApprovalToken:
        """The token the app's approvals component passes on for a vault-verified action:
        the human signed ``challenge_digest(action, target, nonce)``."""
        t, now = ApprovalTarget.of(target), clock.now()
        n = nonce or (self.issuer(action, t) if self.issuer else os.urandom(NONCE_BYTES))
        proof = PasskeyProof(self.assertion(challenge_digest(action, t, n), uv=uv, origin=origin))
        return ApprovalToken(challenge_id="ch_" + b64url(os.urandom(9)), action=action,
                             target=t, method="passkey", nonce=n, issued_at=now,
                             expires_at=now + TOKEN_TTL, verified_by="vaultd",
                             credential_id=self.credential_id, proof=proof)


def nonces(engine: Engine) -> Callable[[str, ApprovalTarget], bytes]:
    """Ask this engine for approval nonces the way the app's approvals component does
    (``approval_challenge``)."""
    def issue(action: str, target: ApprovalTarget) -> bytes:
        r = engine.handle("app", "approval_challenge", {"action": action, "target": {
            "id": target.id, "field": target.field, "draft_id": target.draft_id}})
        return b64url_decode(r["nonce"])
    return issue


def totp_token(code: str, action: ApprovalAction, target: ApprovalTarget | str, *,
               clock: Clock = system_clock, nonce: bytes | None = None) -> ApprovalToken:
    now = clock.now()
    return ApprovalToken(challenge_id="ch_" + b64url(os.urandom(9)), action=action,
                         target=ApprovalTarget.of(target), method="totp",
                         nonce=nonce or os.urandom(NONCE_BYTES), issued_at=now,
                         expires_at=now + TOKEN_TTL, verified_by="vaultd",
                         proof=TotpProof(code))


def make_engine(*, store: Store | None = None, clock: Clock = system_clock,
                server_key: bytes | None = None, rp: RelyingParty = TEST_RP,
                key_writer: Callable[[bytes], None] | None = None) -> Engine:
    return Engine(store or MemoryStore(), server_key or os.urandom(32), clock=clock,
                  kdf=FAST_KDF, rp=rp, key_writer=key_writer)


@contextlib.asynccontextmanager
async def running_vaultd(engine: Engine | None = None, *, role: str | None = "app",
                         peer_role: PeerRole | None = None
                         ) -> AsyncIterator[tuple[VaultdClient, Engine]]:
    """A real daemon on a temporary Unix socket. ``role`` is what every peer is taken for
    (tests cannot change their uid); pass ``peer_role`` to exercise the uid lookup."""
    eng = engine or make_engine()
    with tempfile.TemporaryDirectory(prefix="svd", dir="/tmp") as d:
        path = os.path.join(d, "v.sock")
        server = VaultServer(eng, path, peer_role or (lambda _sock: role), tick_s=3600)
        await server.start()
        client = VaultdClient(path, role=role or "app")  # type: ignore[arg-type]
        try:
            yield client, eng
        finally:
            await client.close()
            await server.stop()

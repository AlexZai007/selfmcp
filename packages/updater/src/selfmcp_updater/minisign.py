"""minisign signatures with libsodium (pynacl): the real ``SignatureVerifier`` for
``release.json`` and the signing half used by the release step (ADR 0074 #1).

Only prehashed signatures (``ED``: Ed25519 over BLAKE2b-512 of the file) are accepted,
and the trusted comment is covered by the global signature, as minisign does. The real
signing key is offline and hardware-backed (owner item B8); nothing here stores one.
"""

from __future__ import annotations

from nacl.exceptions import BadSignatureError
from nacl.signing import SigningKey, VerifyKey

from selfmcp_core.contracts.releases import (
    KEY_ID_BYTES,
    BadSignature,
    PublicKey,
    Signature,
    global_message,
    parse_signature,
    signature_text,
    signed_digest,
)


class Ed25519Verifier:
    def verify(self, payload: bytes, signature: str, key: PublicKey) -> Signature:
        sig = parse_signature(signature)
        if sig.key_id != key.key_id:
            raise BadSignature("release is signed by a key this server does not trust")
        vk = VerifyKey(key.key)
        try:
            vk.verify(signed_digest(payload), sig.signature)
            vk.verify(global_message(sig), sig.global_signature)
        except BadSignatureError as e:
            raise BadSignature("release signature does not match") from e
        return sig


def sign(payload: bytes, secret: SigningKey, key_id: bytes, trusted_comment: str) -> str:
    """minisign-compatible signature text (``ED``) over ``payload``."""
    if len(key_id) != KEY_ID_BYTES:
        raise ValueError("key id must be 8 bytes")
    if "\n" in trusted_comment or "\r" in trusted_comment:
        raise ValueError("trusted comment must be one line")
    sig = secret.sign(signed_digest(payload)).signature
    glob = secret.sign(sig + trusted_comment.encode("utf-8")).signature
    return signature_text(key_id, sig, trusted_comment, glob)


def public_key_of(secret: SigningKey, key_id: bytes) -> PublicKey:
    return PublicKey(key_id=key_id, key=bytes(secret.verify_key))

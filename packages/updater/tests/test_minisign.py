"""Real Ed25519 over release.json with a key generated at test time (no key in the repo)."""

import pytest

from selfmcp_core.contracts.releases import BadSignature, KeyRing, ReleaseError, check_signed
from selfmcp_core.testing.m6_fakes import release
from selfmcp_updater.minisign import Ed25519Verifier
from selfmcp_updater.testing import new_test_key

pytestmark = pytest.mark.m6


def test_signed_release_verifies_and_parses():
    k = new_test_key()
    raw, sig = k.sign_release(release(seq=3))
    rel = check_signed(raw, sig, KeyRing(k.public), Ed25519Verifier())
    assert rel.seq == 3
    assert "trusted comment: seq:3" in sig


def test_tampered_payload_rejected():
    k = new_test_key()
    raw, sig = k.sign_release(release(seq=3))
    with pytest.raises(BadSignature):
        check_signed(raw.replace(b'"seq": 3', b'"seq": 4'), sig, KeyRing(k.public),
                     Ed25519Verifier())


def test_tampered_trusted_comment_rejected():
    k = new_test_key()
    raw, sig = k.sign_release(release(seq=3))
    with pytest.raises(BadSignature):
        Ed25519Verifier().verify(raw, sig.replace("seq:3", "seq:9"), k.public)


def test_other_key_rejected_even_with_same_key_id():
    k, other = new_test_key(), new_test_key()
    raw, sig = k.sign_release(release())
    with pytest.raises(BadSignature, match="does not trust"):
        Ed25519Verifier().verify(raw, sig, other.public)
    forged = type(other.public)(key_id=k.public.key_id, key=other.public.key)
    with pytest.raises(BadSignature, match="does not match"):
        Ed25519Verifier().verify(raw, sig, forged)


def test_legacy_non_prehashed_signature_refused():
    k = new_test_key()
    raw, sig = k.sign_release(release())
    import base64
    lines = sig.splitlines()
    blob = base64.b64decode(lines[1])
    lines[1] = base64.b64encode(b"Ed" + blob[2:]).decode()
    with pytest.raises(ReleaseError, match="prehashed"):
        Ed25519Verifier().verify(raw, "\n".join(lines) + "\n", k.public)


def test_key_rotation_only_through_a_release_signed_by_the_old_key():
    old, new = new_test_key(), new_test_key()
    ring = KeyRing(old.public)
    rotating = release(seq=5, next_key=new.public.to_text())
    raw, sig = old.sign_release(rotating)
    rel = check_signed(raw, sig, ring, Ed25519Verifier())
    ring2 = ring.rotate(rel)
    assert ring2.current == new.public
    # the new key alone could not have introduced itself
    raw2, sig2 = new.sign_release(release(seq=6))
    with pytest.raises(BadSignature):
        check_signed(raw2, sig2, ring, Ed25519Verifier())
    assert check_signed(raw2, sig2, ring2, Ed25519Verifier()).seq == 6


def test_public_key_text_round_trip():
    k = new_test_key()
    from selfmcp_core.contracts.releases import parse_public_key
    assert parse_public_key(k.public.to_text()) == k.public
    assert len(k.public.key_id_hex) == 16

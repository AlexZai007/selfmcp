import os

import pytest

from selfmcp_vaultd import crypto
from selfmcp_vaultd.crypto import CryptoError, KdfParams, Key

pytestmark = [pytest.mark.m3, pytest.mark.vault]


def test_default_kdf_is_the_documented_cost():
    p = KdfParams()
    assert (p.algo, p.memory_kib, p.time_cost, p.parallelism) == ("argon2id", 256 * 1024, 3, 1)
    assert KdfParams.from_json(p.to_json()) == p


def test_seal_open_binds_key_and_aad():
    key, other = os.urandom(32), os.urandom(32)
    blob = crypto.seal(key, b"payload", b"item|1")
    assert b"payload" not in blob and crypto.open_(key, blob, b"item|1") == b"payload"
    assert crypto.seal(key, b"payload", b"item|1") != blob  # fresh nonce each time
    for bad_key, aad, data in ((other, b"item|1", blob), (key, b"item|2", blob),
                               (key, b"item|1", blob[:-1] + bytes([blob[-1] ^ 1])),
                               (key, b"item|1", b"short")):
        with pytest.raises(CryptoError):
            crypto.open_(bad_key, data, aad)


def test_password_kdf_depends_on_password_and_salt():
    p, salt = KdfParams(memory_kib=64, time_cost=1), os.urandom(16)
    a = crypto.password_kek("one " + salt.hex(), salt, p)
    assert len(a) == 32 and a == crypto.password_kek("one " + salt.hex(), salt, p)
    assert a != crypto.password_kek("two " + salt.hex(), salt, p)
    assert a != crypto.password_kek("one " + salt.hex(), os.urandom(16), p)


def test_recovery_phrase_is_24_words_and_checked():
    phrase = crypto.new_recovery_phrase()
    words = phrase.split()
    assert len(words) == 24 and phrase != crypto.new_recovery_phrase()
    assert crypto.recovery_key(phrase) == crypto.recovery_key("  " + phrase.upper() + " ")
    for bad in (" ".join(words[:23]), " ".join([*words[:23], "zzzz"]), ""):
        with pytest.raises(CryptoError):
            crypto.recovery_key(bad)


def test_key_is_zeroed_on_wipe_and_hidden_in_repr():
    raw = os.urandom(32)
    k = Key(raw)
    assert k.raw() == raw and raw.hex() not in repr(k)
    view = memoryview(k._buf)  # the very memory that held the key
    k.wipe()
    assert not k.alive and bytes(view) == bytes(32)
    with pytest.raises(CryptoError):
        k.raw()
    k.wipe()  # idempotent
    with pytest.raises(CryptoError):
        Key(b"short")


def test_prf_kek_needs_32_bytes():
    assert len(crypto.prf_kek(os.urandom(32), os.urandom(16))) == 32
    with pytest.raises(CryptoError):
        crypto.prf_kek(b"x" * 8, os.urandom(16))

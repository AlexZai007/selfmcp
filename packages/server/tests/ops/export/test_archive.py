"""Export archive crypto: slots, frames, tampering (ADR 0074 #5, ADR 0075)."""

from __future__ import annotations

import io
import os
import struct

import pytest

from selfmcp_core.contracts.bundle import CHUNK, MAGIC, BundleError
from selfmcp_server.ops.export import archive

pytestmark = pytest.mark.m6

FAST_KDF = {"name": "argon2id", "time_cost": 1, "memory_kib": 8192, "parallelism": 1}


def _phrase() -> str:
    from selfmcp_vaultd.crypto import new_recovery_phrase

    return new_recovery_phrase()


def _write(payload: bytes, *, phrase: str, password: str | None = None) -> bytes:
    key = os.urandom(32)
    slots = archive.make_slots(key, phrase=phrase, password=password, password_kdf=FAST_KDF)
    header = archive.new_header(app_version="0.1.0", migration_head="0010_m6_ops_history",
                                source_mode="local", slots=slots)
    out = io.BytesIO()
    w = archive.ArchiveWriter(out, header, key)
    for i in range(0, len(payload), 300_000):  # uneven writes
        w.write(payload[i:i + 300_000])
    w.close()
    return out.getvalue()


def _read(blob: bytes, *, phrase: str | None = None, password: str | None = None) -> bytes:
    src = io.BytesIO(blob)
    header = archive.read_header(src)
    key = archive.open_slots(header, phrase=phrase, password=password)
    r = archive.ArchiveReader(src, header, key)
    out = r.read()
    r.drain()
    return out


def _frames(blob: bytes) -> tuple[bytes, list[bytes]]:
    (n,) = struct.unpack(">I", blob[len(MAGIC):len(MAGIC) + 4])
    head_end = len(MAGIC) + 4 + n
    frames, pos = [], head_end
    while pos < len(blob):
        (size,) = struct.unpack(">I", blob[pos:pos + 4])
        frames.append(blob[pos:pos + 4 + size])
        pos += 4 + size
    return blob[:head_end], frames


@pytest.mark.parametrize("size", [0, 1, CHUNK, CHUNK + 1, 2 * CHUNK + 17])
def test_round_trip_any_size(size: int) -> None:
    phrase = _phrase()
    payload = os.urandom(size)
    blob = _write(payload, phrase=phrase)
    assert _read(blob, phrase=phrase) == payload
    assert len(_frames(blob)[1]) == max(1, -(-size // CHUNK))  # always a final frame


def test_password_slot_opens_and_phrase_still_works() -> None:
    phrase, pw = _phrase(), "correct horse battery"
    blob = _write(b"hello", phrase=phrase, password=pw)
    assert _read(blob, password=pw) == b"hello"
    assert _read(blob, phrase=phrase) == b"hello"
    with pytest.raises(archive.WrongKey):
        _read(blob, password="wrong password!")
    with pytest.raises(archive.WrongKey):
        _read(blob, phrase=_phrase())


def test_phrase_only_archive_refuses_password_with_plain_reason() -> None:
    blob = _write(b"x", phrase=_phrase())
    with pytest.raises(archive.WrongKey, match="only with the recovery phrase"):
        _read(blob, password="whatever-password")


def test_mistyped_phrase_is_refused_by_checksum() -> None:
    words = _phrase().split()
    words[3], words[4] = words[4], words[3]
    if words[3] == words[4]:
        pytest.skip("same word twice")
    with pytest.raises(archive.WrongKey):
        archive.phrase_entropy(" ".join(words))


def test_header_reveals_nothing_secret() -> None:
    phrase, pw = _phrase(), "another password"
    blob = _write(b"secret body text", phrase=phrase, password=pw)
    assert b"secret body text" not in blob
    assert phrase.encode() not in blob and " ".join(phrase.split()[:3]).encode() not in blob
    assert pw.encode() not in blob


@pytest.mark.parametrize("attack", ["flip", "reorder", "drop_last", "drop_middle",
                                    "truncate", "swap_header"])
def test_tampering_is_detected(attack: str) -> None:
    phrase = _phrase()
    blob = _write(os.urandom(3 * CHUNK + 5), phrase=phrase)
    head, frames = _frames(blob)
    if attack == "flip":
        f = bytearray(frames[1])
        f[100] ^= 1
        frames[1] = bytes(f)
    elif attack == "reorder":
        frames[0], frames[1] = frames[1], frames[0]
    elif attack == "drop_last":
        frames = frames[:-1]
    elif attack == "drop_middle":
        del frames[1]
    elif attack == "truncate":
        frames[-1] = frames[-1][:-5]
    elif attack == "swap_header":  # header of another archive with the same key is no use
        other = _write(b"", phrase=phrase)
        head = _frames(other)[0]
    with pytest.raises(BundleError):
        _read(head + b"".join(frames), phrase=phrase)


def test_not_an_archive_and_newer_format() -> None:
    with pytest.raises(BundleError, match="not a SelfMCP export"):
        archive.read_header(io.BytesIO(b"PK\x03\x04" + b"\x00" * 40))
    newer = MAGIC[:-1] + b"\x02" + b"\x00\x00\x00\x10"
    with pytest.raises(BundleError, match="newer"):
        archive.read_header(io.BytesIO(newer))


def test_password_kdf_bounds_from_a_hostile_header() -> None:
    with pytest.raises(BundleError):
        archive.password_kek("pw", b"s" * 16, {"name": "argon2id", "time_cost": 1,
                                               "memory_kib": 64 * 1024 * 1024,
                                               "parallelism": 1})

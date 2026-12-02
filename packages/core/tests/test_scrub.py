import base64
from urllib.parse import quote

from selfmcp_core.scrub import REDACTED, Scrubber, encodings

# Secret-shaped values are assembled at runtime so no literal trips secret scanners.
FAKE = "hunter2-" + "x7Q9" * 4


def test_raw_and_encoded_values_are_redacted():
    s = Scrubber([FAKE])
    raw = FAKE.encode()
    for form in (FAKE, quote(FAKE, safe=""), raw.hex(), raw.hex().upper()):
        out = s.scrub(f"before {form} after")
        assert form not in out and REDACTED in out


def test_base64_at_any_offset():
    s = Scrubber([FAKE])
    for prefix in (b"", b"a", b"ab", b"abc"):
        blob = base64.b64encode(prefix + FAKE.encode() + b"tail").decode()
        out = s.scrub(blob)
        assert out != blob, prefix


def test_short_values_ignored():
    s = Scrubber(["abc"])
    assert s.scrub("abc abc") == "abc abc"


def test_patterns():
    s = Scrubber()
    samples = [
        "sk-" + "ant-" + "a" * 30,
        "AK" + "IA" + "ABCDEFGHIJKLMNOP",
        "gh" + "p_" + "b" * 36,
        "smcp_" + "st_" + "c" * 24,
        "eyJ" + "a" * 10 + ".eyJ" + "b" * 10 + "." + "c" * 12,
    ]
    for v in samples:
        assert v not in s.scrub(f"x {v} y"), v
    assert s.scrub("Authorization: Bearer " + "z" * 20) == "Authorization: Bearer " + REDACTED
    assert s.scrub("https://alice:" + "pw" * 4 + "@example.com/") == (
        "https://alice:" + REDACTED + "@example.com/")


def test_scrub_obj_recursive():
    s = Scrubber([FAKE])
    obj = {"a": [FAKE, {"b": (FAKE, 1)}], FAKE: None}
    out = s.scrub_obj(obj)
    assert FAKE not in repr(out)
    assert out["a"][1]["b"][1] == 1


def test_encodings_contains_value():
    assert FAKE in encodings(FAKE)


def test_plain_text_untouched():
    s = Scrubber([FAKE])
    text = "Ordinary note about video generation, 42 items."
    assert s.scrub(text) == text

"""Secret-shaped test values, built at runtime (ADR 0061).

The repository must never hold a literal that a secret scanner (gitleaks over the whole
history in CI) or a reader would take for a real credential. Every value here is built
from parts by a seeded RNG, so it is stable per ``(seed, id)`` and fake by construction:
checksums are valid where a validator needs them (Luhn, IBAN mod 97, SNILS, INN), but the
numbers are random and the issuers fictional.
"""

from __future__ import annotations

import base64
import random
import string
from collections.abc import Callable, Mapping

from selfmcp_installer.contracts.redaction import SecretKind

_ALNUM = string.ascii_letters + string.digits
_UPPER_NUM = string.ascii_uppercase + string.digits
_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
_HEX = "0123456789abcdef"


def _pick(r: random.Random, alphabet: str, n: int) -> str:
    return "".join(r.choice(alphabet) for _ in range(n))


def _luhn_digit(body: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def card(r: random.Random) -> str:
    # The well-known test card prefix with random digits; Luhn-valid, never issued.
    body = "4" + "1" * 5 + _pick(r, string.digits, 9)
    num = body + _luhn_digit(body)
    return " ".join(num[i:i + 4] for i in range(0, 16, 4))


def iban(r: random.Random) -> str:
    country, bank = "GB", "XMPL"  # fictional bank code
    bban = bank + _pick(r, string.digits, 14)
    rearranged = bban + country + "00"
    digits = "".join(str(int(c, 36)) for c in rearranged)
    check = 98 - int(digits) % 97
    raw = f"{country}{check:02d}{bban}"
    return " ".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def snils(r: random.Random) -> str:
    d = [r.randrange(10) for _ in range(9)]
    if d[:3] == [0, 0, 0]:
        d[0] = 1
    s = sum(x * (9 - i) for i, x in enumerate(d))
    cs = s if s < 100 else 0 if s in (100, 101) else s % 101
    cs = 0 if cs == 100 else cs
    n = "".join(map(str, d))
    return f"{n[:3]}-{n[3:6]}-{n[6:]} {cs:02d}"


def inn(r: random.Random) -> str:
    d = [r.randrange(10) for _ in range(10)]
    d[0] = d[0] or 7
    w11 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
    d.append(sum(a * b for a, b in zip(d, w11, strict=True)) % 11 % 10)
    w12 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
    d.append(sum(a * b for a, b in zip(d, w12, strict=True)) % 11 % 10)
    return "".join(map(str, d))


def ru_passport(r: random.Random) -> str:
    return f"{r.randrange(10, 99)} {r.randrange(10, 99):02d} {r.randrange(100000, 999999)}"


def us_ssn(r: random.Random) -> str:
    area = r.choice([a for a in range(100, 666) if a != 666])
    return f"{area:03d}-{r.randrange(1, 100):02d}-{r.randrange(1, 10000):04d}"


def _join(*parts: str) -> str:
    return "".join(parts)


GENERATORS: Mapping[str, Callable[[random.Random], str]] = {
    "anthropic_key": lambda r: _join("sk", "-ant-", "api03-", _pick(r, _ALNUM + "-_", 93),
                                     "AA"),
    "openai_key": lambda r: _join("sk", "-proj-", _pick(r, _ALNUM, 48)),
    "github_token": lambda r: _join("gh", "p_", _pick(r, _ALNUM, 36)),
    "slack_bot": lambda r: _join("xo", "xb-", _pick(r, string.digits, 12), "-",
                                 _pick(r, string.digits, 13), "-", _pick(r, _ALNUM, 24)),
    "aws_key_id": lambda r: _join("AK", "IA", _pick(r, _UPPER_NUM, 16)),
    "aws_secret": lambda r: _pick(r, _ALNUM + "/+", 40),
    "chat_bot_token": lambda r: _join(str(r.randrange(10**9, 10**10)), ":", "AA",
                                    _pick(r, _ALNUM + "_-", 33)),
    "bearer": lambda r: _pick(r, _ALNUM, 40),
    "generic_key": lambda r: _pick(r, _ALNUM, 32),
    "hex32": lambda r: _pick(r, _HEX, 32),
    "password": lambda r: _join(r.choice(["Maple", "Harbor", "Quartz", "Willow"]), "-",
                                r.choice(["river", "candle", "orbit", "meadow"]), "-",
                                _pick(r, string.digits, 4), r.choice("!#%&")),
    "totp_seed": lambda r: _pick(r, _B32, 32),
    "high_entropy": lambda r: _pick(r, _ALNUM, 40),
    "card": card,
    "card_plain": lambda r: card(r).replace(" ", ""),
    "iban": iban,
    "snils": snils,
    "inn": inn,
    "ru_passport": ru_passport,
    "us_ssn": us_ssn,
}

# Filter kind each generator plants (``Detection.kind`` the filter should report).
SECRET_KIND: Mapping[str, SecretKind] = {
    "anthropic_key": "api_key", "openai_key": "api_key", "github_token": "api_key",
    "slack_bot": "api_key", "generic_key": "api_key", "hex32": "api_key",
    "aws_key_id": "aws_key", "aws_secret": "aws_key", "chat_bot_token": "bot_token",
    "bearer": "bearer", "password": "password", "totp_seed": "totp_seed",
    "high_entropy": "high_entropy", "card": "card", "card_plain": "card", "iban": "iban",
    "snils": "snils",
    "inn": "inn", "ru_passport": "ru_passport", "us_ssn": "us_ssn",
}

# Values that look random but are not secrets (canvas ids, data URIs, hashes in code).
BAIT: Mapping[str, Callable[[random.Random], str]] = {
    "canvas": lambda r: _pick(r, _HEX, 16),
    "excalidraw": lambda r: _pick(r, _ALNUM + "_-", 21),
    "fenced_code": lambda r: _pick(r, _HEX, 64),
    "data_uri": lambda r: base64.b64encode(bytes(r.randrange(256) for _ in range(120)))
    .decode("ascii"),
}


def rng(seed: str, ident: str) -> random.Random:
    return random.Random(f"{seed}:{ident}")


def planted_value(kind: str, ident: str, seed: str = "selfmcp-fixtures") -> str:
    return GENERATORS[kind](rng(seed, ident))


def bait_value(kind: str, ident: str, seed: str = "selfmcp-fixtures") -> str:
    return BAIT[kind](rng(seed, "bait:" + ident))


def luhn_ok(number: str) -> bool:
    digits = number.replace(" ", "")
    return digits.isdigit() and _luhn_digit(digits[:-1]) == digits[-1]


def iban_ok(value: str) -> bool:
    raw = value.replace(" ", "")
    rearranged = raw[4:] + raw[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1

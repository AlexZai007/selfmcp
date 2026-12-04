"""Text detectors of the sensitive-data filter (ARCH §13.6).

``detect(rel, text)`` returns the ``Detection``s of one file, non-overlapping, offsets in
characters of ``text``. Order of trust:

1. validators — PEM blocks, known token prefixes, chat bot tokens, ``otpauth://``
   seeds, JWTs, Luhn cards, IBAN mod 97, SNILS/INN checksums, US SSN, RU passport next
   to its keyword;
2. credentials in URLs (userinfo, secret-named query values) and ``Bearer`` values;
3. named values: ``password: x`` / ``пароль: x`` lines, ``"API_KEY": "x"``,
   ``--api-key=x``, ``X-Api-Key = "x"`` (the name says it is a secret, the value looks
   like one);
4. ``detect-secrets`` plugins that match a provider format (no keyword or entropy
   plugins: those are ours);
5. entropy only: **report-only**, never replaced (O20).

Skipped for entropy (only 1–4 count there): ``.canvas`` files, Excalidraw drawings, fenced
code. Data-URI payloads are skipped by everything.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from selfmcp_core.connectors.secretscan import secret_name
from selfmcp_installer.contracts.redaction import Detection, Detector, SecretKind

# ---------------------------------------------------------------- validators

def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def iban_ok(raw: str) -> bool:
    s = raw.replace(" ", "")
    if not 15 <= len(s) <= 34 or not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", s):
        return False
    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def snils_ok(raw: str) -> bool:
    d = re.sub(r"\D", "", raw)
    if len(d) != 11:
        return False
    s = sum(int(x) * (9 - i) for i, x in enumerate(d[:9]))
    cs = s if s < 100 else 0 if s in (100, 101) else s % 101
    return (0 if cs == 100 else cs) == int(d[9:])


def inn_ok(d: str) -> bool:
    n = [int(x) for x in d]
    if len(n) == 10:
        w = (2, 4, 10, 3, 5, 9, 4, 6, 8)
        return sum(a * b for a, b in zip(n, w, strict=False)) % 11 % 10 == n[9]
    if len(n) == 12:
        w11 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
        w12 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
        return (sum(a * b for a, b in zip(n, w11, strict=False)) % 11 % 10 == n[10]
                and sum(a * b for a, b in zip(n, w12, strict=False)) % 11 % 10 == n[11])
    return False


def ssn_ok(area: str, group: str, serial: str) -> bool:
    return (area not in ("000", "666") and not area.startswith("9") and group != "00"
            and serial != "0000")


def entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values()) if n else 0.0


# ---------------------------------------------------------------- patterns

_PREFIX = re.compile(
    r"(?<![A-Za-z0-9_\-])(?:sk-ant-|sk-proj-|sk-|sk_live_|sk_test_|rk_live_|rk_test_|"
    r"ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|glpat-|xox[abprs]-|AIza|ya29\.|hf_|npm_|pypi-|"
    r"shpat_|dop_v1_|smcp_)[A-Za-z0-9_\-]{16,}")
_AWS_ID = re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")
_BOT = re.compile(r"(?<![\w:])\d{8,10}:[A-Za-z0-9_\-]{35}(?![\w\-])")
_JWT = re.compile(r"(?<![\w\-])eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
_OTPAUTH = re.compile(r"otpauth://[^\s\"'<>]*?[?&]secret=([A-Za-z2-7=]{16,})", re.I)
_CARD = re.compile(r"(?<![\w\-])(?:\d[ \-]?){12,18}\d(?![\w\-])")
_CARD_GROUPED = re.compile(r"^\d{4}(?:[ \-]\d{4}){2,3}(?:[ \-]\d{1,4})?$")
_CARD_WORD = re.compile(r"(?i)\b(card|карт|visa|mastercard|amex|maestro|мир|bank|банк|"
                        r"debit|credit|дебет|кредит)")
_IBAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?"
                   r"(?![A-Za-z0-9])")
_SNILS = re.compile(r"(?<![\d\-])\d{3}-\d{3}-\d{3}[ \-]\d{2}(?![\d\-])")
_INN = re.compile(r"(?i)(?:ИНН|\bINN\b|\bTIN\b)\s*[:№#]?\s*(\d{12}|\d{10})(?!\d)")
_PASSPORT = re.compile(r"(?i)(?:паспорт|passport)[^\n\d]{0,24}(\d{2} ?\d{2} ?\d{6})(?!\d)")
_SSN = re.compile(r"(?<![\d\-])(\d{3})-(\d{2})-(\d{4})(?![\d\-])")
_URL = re.compile(r"[a-z][a-z0-9+.\-]*://[^\s\"'<>`)\]]+", re.I)
_BEARER = re.compile(r"(?i)\b(?:bearer|token)\s+([A-Za-z0-9._~+/=\-]{16,})")
# "name": "value" (JSON/TOML/YAML with quoted keys)
_QUOTED = re.compile(r"[\"']([A-Za-z_][\w.\-]{0,63})[\"']\s*[:=]\s*[\"']([^\"'\n]+)[\"']")
# NAME=value, --name=value, name: value, name = "value"
_BARE = re.compile(r"(?<![\w\-])(?:--?)?([A-Za-z_][\w.\-]{0,63})\s*(?::\s|=)\s*[\"']?"
                   r"([^\s\"',;]+)")
# Markdown/prose: "<label>: value" (or "<label> - value") on one line
_LABEL = re.compile(r"(?m)^[ \t]*(?:[-*+][ \t]+)?(?P<label>[^\n:=\"'{}]{1,60}?)"
                    r"(?:[ \t]*(?P<colon>[:=])|[ \t]+[-\u2013\u2014][ \t]+)"
                    r"[ \t]*(?P<value>[^\n]*?)[ \t]*$")
# JSON/TOML argv: "--api-key", "value" (the flag and its value as two array items)
_ARG_PAIR = (re.compile(r'"(--?[A-Za-z][\w.\-]{0,63})"\s*,\s*"([^"\\\n]*)"'),
             re.compile(r"'(--?[A-Za-z][\w.\-]{0,63})'\s*,\s*'([^'\\\n]*)'"))
# "user@example.com / value": a login and its password
_EMAIL_PAIR = re.compile(r"(?<![\w.+\-])[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+[ \t]*/[ \t]*"
                         r"(?P<pw>[^\s|]+)")
_LOGIN_PAIR = re.compile(r"^(?P<login>[^\s/]{2,64})[ \t]+/[ \t]+(?P<pw>\S+)$")
_TABLE_ROW = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$")
# "Password for the router:", "Пароль от почты:" - the secret word, then what it is for
_QUALIFIER = frozenset({"for", "to", "of", "from", "on", "at", "от", "для", "на", "к"})
_DATA_URI = re.compile(r"data:[\w/+.\-]+;base64,[A-Za-z0-9+/=]+")
_FENCE = re.compile(r"(?ms)^[ \t]*(```|~~~)[^\n]*\n.*?^[ \t]*\1[ \t]*$")
_TOKEN = re.compile(r"[A-Za-z0-9+/=_\-.~]{20,}")

_PASSWORD_NAME = re.compile(r"(?i)(pass(word|wd|phrase|code)?|pwd|парол|"
                            r"(?<![a-zа-я])(?:pin|пин)(?:[_\- ]?(?:code|код))?(?![a-zа-я])|"
                            r"пин-?код|(?:^|[_\s])wi-?fi$|(?:^|[_\s])вай-?фай$|^wlan$)")
# PIN-style names: a short value (4+ characters, digits allowed alone) still counts
_PIN_NAME = re.compile(r"(?i)(?<![a-zа-я])(?:pin|пин)(?![a-zа-я])|pin_?code|пин-?код|"
                       r"passcode")
# a bare network label ("Wi-Fi:", "WLAN:") often holds the network name, not the key:
# such a value is only highlighted (report-only); "Wi-Fi password:" stays a validator hit
_NET_NAME = re.compile(r"(?i)(?:^|[_\s])(?:wi-?fi|вай-?фай|wlan)$")
_PW_WORD = re.compile(r"(?i)pass|pwd|парол|(?<![a-zа-я])(?:pin|пин)(?![a-zа-я])")
_KEY_NAME = re.compile(r"(?i)(token|secret|key|hash|auth|credential|bearer|cookie|private|"
                       r"session|seed|totp|2fa|otp\b|ключ|токен|секрет)")
_NOT_KEY_NAME = re.compile(r"(?i)(\bid$|_id$|key_?id$|keyword|keys?$_?name|monkey|author|"
                           r"public|hashtag|path$|file$|url$|dir$|type$|mode$|size$|ttl$|"
                           r"timeout$|expires?$|length$|count$)")
_PLACEHOLDER = re.compile(r"(?i)^(\*+|x{3,}|\.{3,}|<[^>]*>|\$\{?\w+\}?|%\w+%|\{\{.*\}\}|"
                          r"\{(secret|config)\.\w+\}|«vault:.*»|null|none|true|false|"
                          r"changeme|password|secret|example|your[_\- ].*|todo|tbd|-)$")
_CODEY = re.compile(r"[()\[\]{}<>$`]")
_PROSE_EXT = (".md", ".txt", "")


@dataclass(frozen=True)
class _Hit:
    start: int
    end: int
    kind: SecretKind
    detector: Detector
    rank: int  # lower wins
    report_only: bool = False


def _line(text: str, at: int) -> str:
    end = text.find("\n", at)
    return text[text.rfind("\n", 0, at) + 1:len(text) if end < 0 else end]


def _classify_name(name: str) -> SecretKind | None:
    n = name.strip().lower()
    if not n or _NOT_KEY_NAME.search(n):
        return None
    if _PASSWORD_NAME.search(n):
        return "password"
    if re.search(r"totp|2fa|\botp\b|seed", n):
        return "totp_seed"
    if "authorization" in n:
        return "bearer"
    if _KEY_NAME.search(n) or secret_name(n):
        return "aws_key" if "aws" in n else "api_key"
    return None


def _value_ok(kind: SecretKind, v: str, *, pin: bool = False) -> bool:
    v = v.strip()
    if not v or _PLACEHOLDER.match(v) or v.startswith(("http://", "https://", "/", "./",
                                                      "~/", "file:")):
        return False
    if kind == "password":
        if pin and " " not in v and 4 <= len(v) < 6:  # "PIN: 4821"
            return len(set(v)) >= 2 and not _CODEY.search(v)
        return 6 <= len(v) <= 128 and not _CODEY.search(v) and v.count(" ") <= 4
    if " " in v or _CODEY.search(v) or len(v) < 12:
        return False
    if re.fullmatch(r"[\d.]+", v) or re.fullmatch(r"v?\d+(\.\d+)+.*", v):
        return False
    return entropy(v) >= 3.0


def _pw_like(v: str) -> bool:
    """A password written without a ``password:`` label must look like one: a digit with
    letters, a symbol, or mixed case (not a plain word such as "changed")."""
    if len(v) < 6 or "://" in v or "@" in v:
        return False
    return bool((re.search(r"\d", v) and re.search(r"[^\W\d_]", v))
                or re.search(r"[^\w\s]", v)
                or (re.search(r"[a-zа-я]", v) and re.search(r"[A-ZА-Я]", v[1:])))


_DATEISH = re.compile(r"^\d{1,4}[-./:]\d{1,2}(?:[-./:T]\d{1,4})*[A-Za-z]{0,3}$")
_VERSIONISH = re.compile(r"(?i)^v?\d+(?:\.\d+)+(?:[-+.][\w.]+)?$")


def _short_mixed(v: str) -> bool:
    """A short single token after a plain ``label:`` that mixes at least three of
    lower case, upper case, digits and symbols ("Qw3rty!9"): too short for the entropy
    pass (20+), so the review highlights it, report-only (O20), never moved unasked."""
    if not 6 <= len(v) < 20 or " " in v or _PLACEHOLDER.match(v) or _CODEY.search(v):
        return False
    if "://" in v or "@" in v or v.startswith(("/", "./", "~/", "#", "+")) or \
            _DATEISH.match(v) or _VERSIONISH.match(v):
        return False
    classes = sum(bool(re.search(p, v)) for p in (r"[a-zа-я]", r"[A-ZА-Я]", r"\d",
                                                  r"[^\w\s]"))
    return classes >= 3 and bool(re.search(r"\d", v)) and bool(re.search(r"[^\W\d_]", v))


def _unwrap(value: str) -> tuple[int, str]:
    """``value`` without surrounding blanks, Markdown emphasis and quotes, and how many
    characters were cut at the front: ``**Password:** x`` leaves ``** x`` after the
    colon, and the secret is ``x``."""
    lead = len(value) - len(value.lstrip())
    v = value.strip()
    m = re.match(r"[*_]{1,3}[ \t]+", v)  # closing emphasis of a bold label
    if m:
        lead += m.end()
        v = v[m.end():]
    m = re.fullmatch(r"([*_]{1,3})(\S.*?)\1", v)  # **value**
    if m:
        lead += len(m.group(1))
        v = m.group(2)
    else:
        m = re.search(r"\S([*_]{2,3})$", v)  # "**Password: value**": the bold ends here
        if m:
            v = v[:m.start(1)]
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'`":
        lead += 1
        v = v[1:-1]
    return lead, v


def _named(start: int, name: str, value: str, *, pin: bool | None = None) -> Iterator[_Hit]:
    kind = _classify_name(name)
    if pin is None:
        pin = bool(_PIN_NAME.search(name))
    if kind is None:
        return
    lead, v = _unwrap(value)
    m = re.match(r"(?i)^(bearer|basic|token)\s+", v)
    if m:
        lead += m.end()
        v = v[m.end():]
        kind = "bearer"
    if _bare_net(name):  # "Wi-Fi: HomeNet": one token that looks like a key, shown only
        if " " not in v.strip() and _pw_like(v.strip()) and _value_ok(kind, v):
            yield _Hit(start + lead, start + lead + len(v), kind, "validator", 2,
                       report_only=True)
        return
    if _value_ok(kind, v, pin=pin):
        yield _Hit(start + lead, start + lead + len(v), kind, "validator", 2)


def _bare_net(name: str) -> bool:
    n = name.strip().replace(" ", "_")
    return bool(_NET_NAME.search(n)) and not _PW_WORD.search(n)


def _hits(rel: str, text: str) -> Iterator[_Hit]:
    for m in _PEM.finditer(text):
        yield _Hit(m.start(), m.end(), "private_key", "validator", 0)
    for m in _OTPAUTH.finditer(text):
        yield _Hit(m.start(1), m.end(1), "totp_seed", "validator", 0)
    for m in _PREFIX.finditer(text):
        yield _Hit(m.start(), m.end(), "api_key", "validator", 0)
    for m in _AWS_ID.finditer(text):
        yield _Hit(m.start(), m.end(), "aws_key", "validator", 0)
    for m in _BOT.finditer(text):
        yield _Hit(m.start(), m.end(), "bot_token", "validator", 0)
    for m in _JWT.finditer(text):
        yield _Hit(m.start(), m.end(), "bearer", "validator", 0)
    for m in _CARD.finditer(text):
        raw = m.group()
        digits = re.sub(r"\D", "", raw)
        if not 13 <= len(digits) <= 19 or digits[0] not in "23456" \
                or len(set(digits)) < 4 or not luhn_ok(digits):
            continue
        if _CARD_GROUPED.match(raw) or _CARD_WORD.search(_line(text, m.start())) \
                or _CARD_WORD.search(_table_header(text, m.start())):
            yield _Hit(m.start(), m.end(), "card", "validator", 0)
    for m in _IBAN.finditer(text):
        raw = m.group()
        while raw and not iban_ok(raw):  # the match may run into the next word
            cut = raw.rfind(" ")
            if cut <= 4:
                raw = ""
                break
            raw = raw[:cut]
        if raw:
            yield _Hit(m.start(), m.start() + len(raw), "iban", "validator", 0)
    for m in _SNILS.finditer(text):
        if snils_ok(m.group()):
            yield _Hit(m.start(), m.end(), "snils", "validator", 0)
    for m in _INN.finditer(text):
        if inn_ok(m.group(1)):
            yield _Hit(m.start(1), m.end(1), "inn", "validator", 0)
    for m in _PASSPORT.finditer(text):
        yield _Hit(m.start(1), m.end(1), "ru_passport", "validator", 0)
    for m in _SSN.finditer(text):
        if ssn_ok(*m.groups()):
            yield _Hit(m.start(), m.end(), "us_ssn", "validator", 0)
    # credentials inside URLs
    for m in _URL.finditer(text):
        yield from _url_hits(m.start(), m.group())
    for m in _BEARER.finditer(text):
        if _value_ok("bearer", m.group(1)):
            yield _Hit(m.start(1), m.end(1), "bearer", "validator", 1)
    # named values; prose labels first (they see the whole label, e.g. "AWS ...")
    if rel.lower().endswith(_PROSE_EXT) or "." not in rel.rsplit("/", 1)[-1]:
        yield from _prose_hits(text)
    for rx in _ARG_PAIR:
        for m in rx.finditer(text):
            yield from _named(m.start(2), m.group(1).lstrip("-"), m.group(2))

    for m in _QUOTED.finditer(text):
        yield from _named(m.start(2), m.group(1), m.group(2))
    for m in _BARE.finditer(text):
        yield from _named(m.start(2), m.group(1), m.group(2))


def _table_header(text: str, at: int) -> str:
    """The first row of the Markdown table holding offset ``at`` ("" outside a table)."""
    if not _TABLE_ROW.match(_line(text, at).rstrip("\r")):
        return ""
    head = text.rfind("\n", 0, at) + 1
    while head > 0:
        prev = text.rfind("\n", 0, head - 1) + 1
        if not _TABLE_ROW.match(text[prev:head - 1].rstrip("\r")):
            break
        head = prev
    return _line(text, head)


def _label_kind(words: list[str]) -> tuple[SecretKind | None, str, bool]:
    """Secret kind of a prose label, the name to classify the value with, and whether the
    label only *starts* with the secret word ("Password for the router")."""
    last = words[-1]
    # the label must end with the secret word ("AWS secret access key:"), not merely
    # contain it ("cache key from the build log, keep for later:")
    if _classify_name(last) is not None or (
            len(words) > 1 and _classify_name("_".join(words[-2:])) is not None
            and _classify_name(words[-2]) is not None):
        tail = " ".join(words[-3:])
        kind = _classify_name(tail.replace(" ", "_")) or _classify_name(last)
        if kind == "api_key" and any(w.lower() == "aws" for w in words):
            kind = "aws_key"
        # "PIN code": the last word alone ("code") names nothing; use the two words
        name = last if kind == "password" and _classify_name(last) is not None \
            else tail.replace(" ", "_")
        return kind, name, False
    # "Password for gmail", "Пароль от почты": the secret word, a qualifier, 1-3 words
    if 3 <= len(words) <= 5 and words[1].lower() in _QUALIFIER:
        kind = _classify_name(words[0])
        return kind, words[0], True
    return None, "", False


def _prose_hits(text: str) -> Iterator[_Hit]:
    for m in _LABEL.finditer(text):
        label = m.group("label")
        value = m.group("value")
        vstart = m.start("value")
        lead, v = _unwrap(value)
        vstart += lead
        pair = _LOGIN_PAIR.match(v)
        if pair and "://" not in pair.group("login"):  # "gmail: user / password"
            pw = pair.group("pw")
            if _pw_like(pw) and _value_ok("password", pw):
                yield _Hit(vstart + pair.start("pw"), vstart + pair.end("pw"), "password",
                           "validator", 2)
            continue
        words = re.findall(r"[\w\-]+", label)
        if not words or len(words) > 6:
            continue
        kind, name, qualified = _label_kind(words)
        if kind is None:
            if m.group("colon") == ":" and _short_mixed(v):  # "gmail: Qw3rty!9"
                yield _Hit(vstart, vstart + len(v), "high_entropy", "entropy", 8,
                           report_only=True)
            continue
        pin = bool(_PIN_NAME.search(label))
        strict = qualified or m.group("colon") is None  # new forms: one token, looks real
        if kind != "password" or strict:
            parts = v.split()
            if strict and len(parts) != 1:
                continue
            v = parts[0] if parts else ""
        if strict and kind == "password" and not (_pw_like(v) or (pin and v.isdigit())):
            continue
        for h in _named(vstart, name, v, pin=pin):
            yield _Hit(h.start, h.end, h.kind if h.kind == "bearer" else kind,
                       "validator", 2, report_only=h.report_only)
    for m in _EMAIL_PAIR.finditer(text):
        pw = m.group("pw")
        if _pw_like(pw) and _value_ok("password", pw):
            yield _Hit(m.start("pw"), m.end("pw"), "password", "validator", 2)
    yield from _table_hits(text)


def _cells(row: str) -> list[tuple[int, str]]:
    """``(offset in row, cell text)`` of a Markdown table row."""
    out, pos = [], row.index("|") + 1
    body = row.rstrip().rstrip("\r")
    while True:
        nxt = body.find("|", pos)
        if nxt < 0:
            break
        out.append((pos, body[pos:nxt]))
        pos = nxt + 1
    return out


def _table_hits(text: str) -> Iterator[_Hit]:
    """Cells of a Markdown table column whose header names a secret (``| Password |``)."""
    lines = text.split("\n")
    offs, pos = [], 0
    for ln in lines:
        offs.append(pos)
        pos += len(ln) + 1
    i = 0
    while i + 1 < len(lines):
        head, sep = lines[i].rstrip("\r"), lines[i + 1].rstrip("\r")
        if not (_TABLE_ROW.match(head) and _TABLE_SEP.match(sep)):
            i += 1
            continue
        cols = {}
        for k, (_o, cell) in enumerate(_cells(head)):
            words = re.findall(r"[\w\-]+", cell)
            if words and len(words) <= 4:
                kind, name, _q = _label_kind(words)
                if kind is not None:
                    cols[k] = name
        j = i + 2
        while j < len(lines) and _TABLE_ROW.match(lines[j].rstrip("\r")):
            for k, (o, cell) in enumerate(_cells(lines[j])):
                if k in cols:
                    lead, v = _unwrap(cell)
                    if v and " " not in v:
                        yield from _named(offs[j] + o + lead, cols[k], v)
            j += 1
        i = j


def _url_hits(start: int, url: str) -> Iterator[_Hit]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return
    if "@" in parts.netloc:
        userinfo = parts.netloc.rsplit("@", 1)[0]
        if ":" in userinfo:
            pw = userinfo.split(":", 1)[1]
            off = url.find(userinfo) + len(userinfo) - len(pw)
            if pw and not _PLACEHOLDER.match(unquote(pw)):
                yield _Hit(start + off, start + off + len(pw), "password", "validator", 1)
    if not parts.query:
        return
    qstart = url.find("?") + 1
    pos = qstart
    for pair in parts.query.split("&"):
        k, sep, v = pair.partition("=")
        voff = pos + len(k) + len(sep)
        pos += len(pair) + 1
        if not sep or not v:
            continue
        kind = _classify_name(unquote(k))
        if kind is not None and (kind == "password" or _value_ok(kind, unquote(v))) \
                and not _PLACEHOLDER.match(unquote(v)):
            yield _Hit(start + voff, start + voff + len(v),
                       "totp_seed" if kind == "totp_seed" else kind, "validator", 1)


# ---------------------------------------------------------------- detect-secrets

# Provider formats only; chat bot tokens are our own `_BOT` validator.
_DS_PLUGINS = (
    "AWSKeyDetector", "ArtifactoryDetector", "AzureStorageKeyDetector",
    "DiscordBotTokenDetector", "GitHubTokenDetector", "GitLabTokenDetector",
    "JwtTokenDetector", "MailchimpDetector", "NpmDetector", "OpenAIDetector",
    "PrivateKeyDetector", "PypiTokenDetector", "SendGridDetector", "SlackDetector",
    "SquareOAuthDetector", "StripeDetector",
    "TwilioKeyDetector")
_DS_KIND: dict[str, SecretKind] = {
    "AWS Access Key": "aws_key", "Private Key": "private_key",
    "JSON Web Token": "bearer"}


def _ds_kind(secret_type: str) -> SecretKind:
    if "Bot Token" in secret_type:
        return "bot_token"
    return _DS_KIND.get(secret_type, "api_key")


def _ds_hits(text: str) -> Iterator[_Hit]:
    try:
        from detect_secrets.core.scan import scan_line
        from detect_secrets.settings import transient_settings
    except ImportError:  # pragma: no cover - a declared dependency
        return
    with transient_settings({"plugins_used": [{"name": n} for n in _DS_PLUGINS]}):
        pos = 0
        for line in text.splitlines(keepends=True):
            if len(line) < 4000:
                for s in scan_line(line.rstrip("\r\n")):
                    value = s.secret_value or ""
                    if len(value) < 8:
                        continue
                    i = line.find(value)
                    while i >= 0:
                        yield _Hit(pos + i, pos + i + len(value),
                                   _ds_kind(s.type), "detect_secrets", 3)
                        i = line.find(value, i + 1)
            pos += len(line)


# ---------------------------------------------------------------- the filter

def _spans(rx: re.Pattern[str], text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in rx.finditer(text)]


def _inside(spans: list[tuple[int, int]], a: int, b: int) -> bool:
    return any(s < b and a < e for s, e in spans)


def is_excalidraw(rel: str, text: str) -> bool:
    return rel.lower().endswith((".excalidraw", ".excalidraw.md", ".excalidraw.json")) \
        or text.lstrip().startswith("---\nexcalidraw-plugin:")


def _pathish(tok: str) -> bool:
    segs = tok.split("/")
    return len(segs) >= 3 and sum(bool(re.search(r"[a-z]{3}", s)) for s in segs) >= len(segs) - 1


def _looks_random(tok: str) -> bool:
    if tok.startswith(("http", "/", ".", "~", "-")) or tok.count(".") >= 2 \
            or _pathish(tok):
        return False
    classes = sum(bool(re.search(p, tok)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    return classes >= 2 and entropy(tok) >= 3.5


def detect(rel: str, text: str, *, use_detect_secrets: bool = True) -> list[Detection]:
    """All detections of one file, sorted by offset, without overlaps."""
    data_uris = _spans(_DATA_URI, text)
    no_entropy = data_uris + _spans(_FENCE, text)
    if rel.lower().endswith(".canvas") or is_excalidraw(rel, text):
        no_entropy = [(0, len(text))]
    hits = [h for h in _hits(rel, text) if not _inside(data_uris, h.start, h.end)]
    if use_detect_secrets:
        hits += [h for h in _ds_hits(text) if not _inside(data_uris, h.start, h.end)]
    hits.sort(key=lambda h: (h.rank, -(h.end - h.start), h.start))
    taken: list[_Hit] = []
    for h in hits:
        if not any(t.start < h.end and h.start < t.end for t in taken):
            taken.append(h)
    spans = [(t.start, t.end) for t in taken]
    for m in _TOKEN.finditer(text):
        tok = m.group().strip(".-=")
        a = m.start() + m.group().find(tok)
        b = a + len(tok)
        if len(tok) >= 20 and _looks_random(tok) and not _inside(spans, a, b) \
                and not _inside(no_entropy, a, b):
            taken.append(_Hit(a, b, "high_entropy", "entropy", 9, report_only=True))
    return [Detection(rel, t.start, t.end - t.start, t.kind, t.detector,
                      report_only=t.report_only)
            for t in sorted(taken, key=lambda t: t.start)]

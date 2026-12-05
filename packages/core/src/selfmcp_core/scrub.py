"""Single scrub layer for every persisted or logged string (ARCH §4.5, §12.1, S22).

Two sources of redaction:
1. Known secret values injected at runtime (``register_secret``), matched raw and in
   common encodings: URL-quoted, hex, standard/URL-safe base64 at any byte offset.
2. Secret-shaped patterns (API keys, tokens, JWTs, PEM keys, URL credentials).

Use the module-level helpers (process-wide scrubber) or a private ``Scrubber``.
"""

from __future__ import annotations

import base64
import re
import threading
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote, quote_plus

REDACTED = "[redacted]"
MIN_SECRET_LEN = 6

# (pattern, replacement). Replacement may keep a non-secret prefix via \g<1>.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     REDACTED),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}"), REDACTED),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"), REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"), REDACTED),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"), REDACTED),
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), REDACTED),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"), REDACTED),  # Telegram bot token
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), REDACTED),
    (re.compile(r"\bsmcp_(?:at|rt|st|gat|grt)_[A-Za-z0-9_\-]{16,}"), REDACTED),
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/\-]{12,}=*"), r"\g<1>" + REDACTED),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd)\s*[=:]\s*)[^\s&\"',;]{6,}"),
     r"\g<1>" + REDACTED),
    (re.compile(r"(://[^/\s:@]+:)[^@\s/]+(@)"), r"\g<1>" + REDACTED + r"\g<2>"),
]


def _b64_variants(raw: bytes) -> set[str]:
    """Substrings that appear in base64 of any text containing ``raw`` at any offset."""
    out: set[str] = set()
    n = len(raw)
    for k in range(3):
        padded = b"\0" * k + raw
        start = -(-8 * k // 6)  # ceil(8k/6): first char fully inside the value
        end = (8 * (k + n)) // 6  # chars fully inside the value
        for enc in (base64.b64encode(padded), base64.urlsafe_b64encode(padded)):
            s = enc.decode("ascii")[start:end]
            if len(s) >= MIN_SECRET_LEN:
                out.add(s)
    return out


def encodings(value: str) -> set[str]:
    """All encoded forms of ``value`` that the scrubber redacts."""
    raw = value.encode("utf-8")
    forms = {value, quote(value, safe=""), quote_plus(value), raw.hex(), raw.hex().upper()}
    forms |= _b64_variants(raw)
    return {f for f in forms if len(f) >= MIN_SECRET_LEN}


class Scrubber:
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._lock = threading.Lock()
        self._forms: set[str] = set()
        self._re: re.Pattern[str] | None = None
        for s in secrets:
            self.add_secret(s)

    def add_secret(self, value: str) -> None:
        if not value or len(value) < MIN_SECRET_LEN:
            return
        with self._lock:
            new = encodings(value) - self._forms
            if not new:
                return
            self._forms |= new
            alts = sorted(self._forms, key=len, reverse=True)
            self._re = re.compile("|".join(re.escape(a) for a in alts))

    def clear(self) -> None:
        with self._lock:
            self._forms.clear()
            self._re = None

    def scrub(self, text: str) -> str:
        if not text:
            return text
        rx = self._re
        if rx is not None:
            text = rx.sub(REDACTED, text)
        for pat, repl in _PATTERNS:
            text = pat.sub(repl, text)
        return text

    def scrub_obj(self, obj: Any) -> Any:
        """Recursively scrub strings in dicts/lists/tuples (keys and values)."""
        if isinstance(obj, str):
            return self.scrub(obj)
        if isinstance(obj, dict):
            return {self.scrub_obj(k): self.scrub_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.scrub_obj(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self.scrub_obj(v) for v in obj)
        return obj


default_scrubber = Scrubber()


def register_secret(value: str) -> None:
    default_scrubber.add_secret(value)


def scrub(text: str) -> str:
    return default_scrubber.scrub(text)


def scrub_obj(obj: Any) -> Any:
    return default_scrubber.scrub_obj(obj)

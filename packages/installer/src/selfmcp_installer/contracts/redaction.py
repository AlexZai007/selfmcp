"""Filter output and the redaction map (ARCH §13.6, PLAN M5 "Interfaces").

``Detection`` is what a detector reports before the owner confirms it; entropy-only hits
are ``report_only`` (O20) and are never replaced. A confirmed detection becomes a vault
item with a generic title and a ``Redaction(path, offset, original, vault_ref)``: the text
is replaced by ``«vault:<vault_ref>»``. All redactions of one install form the
``RedactionMap`` stored as the vault item ``migration/redaction-map`` with a "restore
original text" action, so ``restore(apply(text)) == text`` must always hold.

``path`` is the file's path relative to its source root (vault root, ``~/.claude``, ...),
POSIX-style on every OS, so the map is the same on macOS and Windows. ``offset`` counts
characters (not bytes) in the original text.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

SecretKind = Literal[
    "api_key",          # provider keys by prefix (sk-ant-, sk-, xoxb-, ghp_, ...)
    "aws_key",          # AWS access key id / secret pair
    "bot_token",        # chat bot tokens (`<digits>:<35 chars>`)
    "bearer",           # Authorization header values
    "password",         # "password:" / "пароль:" lines, URL userinfo
    "totp_seed",        # otpauth:// secrets, base32 seeds near "totp"/"2fa"
    "private_key",      # PEM blocks
    "card",             # Luhn-valid card numbers
    "iban",
    "ru_passport",      # series + number near the keyword
    "snils",
    "inn",
    "us_ssn",
    "high_entropy",     # entropy only: report-only, never replaced (O20)
    "identity_document",  # image: score >= 0.8 → vault ``document``
]
Detector = Literal["validator", "detect_secrets", "entropy", "llm", "image_heuristic",
                   "image_ocr"]
VAULT_REF = re.compile(r"^[a-z0-9][a-z0-9/_.-]{0,79}$")
REDACTION_MAP_REF = "migration/redaction-map"
REDACTION_MAP_SCHEMA = "selfmcp.redaction-map/v1"


class RedactionError(ValueError):
    pass


def _rel_posix(path: str) -> str:
    if not path or path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path) \
            or "\\" in path or any(p in ("", ".", "..") for p in path.split("/")):
        raise RedactionError(f"path must be relative and POSIX-style: {path!r}")
    return path


@dataclass(frozen=True)
class Detection:
    path: str
    offset: int
    length: int
    kind: SecretKind
    detector: Detector
    score: float = 1.0  # images: document score; text validators: 1.0
    report_only: bool = False

    def __post_init__(self) -> None:
        _rel_posix(self.path)
        if self.offset < 0 or self.length <= 0:
            raise RedactionError("offset/length out of range")
        if not 0.0 <= self.score <= 1.0:
            raise RedactionError("score must be within 0..1")
        if self.kind == "high_entropy" and not self.report_only:
            raise RedactionError("entropy-only hits are report-only (O20)")

    @property
    def end(self) -> int:
        return self.offset + self.length


@dataclass(frozen=True)
class Redaction:
    path: str
    offset: int
    original: str = field(repr=False)
    vault_ref: str = ""

    def __post_init__(self) -> None:
        _rel_posix(self.path)
        if self.offset < 0 or not self.original:
            raise RedactionError("empty or negative redaction")
        if not VAULT_REF.match(self.vault_ref):
            raise RedactionError(f"bad vault ref {self.vault_ref!r}")
        if self.original in self.vault_ref:
            raise RedactionError("the vault title must not contain the secret")

    @property
    def end(self) -> int:
        return self.offset + len(self.original)

    @property
    def placeholder(self) -> str:
        return f"«vault:{self.vault_ref}»"


def _ordered(redactions: Iterable[Redaction]) -> list[Redaction]:
    rs = sorted(redactions, key=lambda r: r.offset)
    for a, b in itertools.pairwise(rs):
        if b.offset < a.end:
            raise RedactionError(f"overlapping redactions at {a.offset} and {b.offset}")
    return rs


def apply(text: str, redactions: Iterable[Redaction]) -> str:
    """Replace every original with its placeholder; all redactions belong to one file."""
    rs = _ordered(redactions)
    if len({r.path for r in rs}) > 1:
        raise RedactionError("redactions of several files")
    out, pos = [], 0
    for r in rs:
        if text[r.offset:r.end] != r.original:
            raise RedactionError(f"{r.path}@{r.offset}: text changed since detection")
        out += [text[pos:r.offset], r.placeholder]
        pos = r.end
    out.append(text[pos:])
    return "".join(out)


def restore(redacted: str, redactions: Iterable[Redaction]) -> str:
    """Inverse of ``apply`` ("restore original text")."""
    rs = _ordered(redactions)
    out, pos, delta = [], 0, 0
    for r in rs:
        at = r.offset + delta
        if redacted[at:at + len(r.placeholder)] != r.placeholder:
            raise RedactionError(f"{r.path}@{r.offset}: placeholder not found")
        out += [redacted[pos:at], r.original]
        pos = at + len(r.placeholder)
        delta += len(r.placeholder) - len(r.original)
    out.append(redacted[pos:])
    return "".join(out)


@dataclass(frozen=True)
class RedactionMap:
    """Every replacement of one install; stored only inside the vault."""

    redactions: tuple[Redaction, ...] = field(default=(), repr=False)

    def for_path(self, path: str) -> tuple[Redaction, ...]:
        return tuple(r for r in self.redactions if r.path == path)

    def paths(self) -> list[str]:
        return sorted({r.path for r in self.redactions})

    def to_vault_json(self) -> str:
        return json.dumps({"schema": REDACTION_MAP_SCHEMA, "redactions": [
            {"path": r.path, "offset": r.offset, "original": r.original,
             "vault_ref": r.vault_ref} for r in self.redactions]}, ensure_ascii=False)

    @classmethod
    def from_vault_json(cls, raw: str) -> RedactionMap:
        data: Any = json.loads(raw)
        if not isinstance(data, dict) or data.get("schema") != REDACTION_MAP_SCHEMA:
            raise RedactionError("not a redaction map")
        rs = tuple(Redaction(str(d["path"]), int(d["offset"]), str(d["original"]),
                             str(d["vault_ref"])) for d in data["redactions"])
        for p in {r.path for r in rs}:
            _ordered(r for r in rs if r.path == p)
        return cls(rs)


def precision_recall(found: Sequence[tuple[str, str]],
                     truth: Sequence[tuple[str, str]]) -> tuple[float, float]:
    """Precision and recall over ``(path, value-or-kind)`` keys (the CI gate on fixtures is
    precision ≥ 0.9, recall ≥ 0.95, ARCH §13.6). Report-only hits are left out by the
    caller. Empty sets count as perfect."""
    f, t = set(found), set(truth)
    hit = len(f & t)
    precision = hit / len(f) if f else 1.0
    recall = hit / len(t) if t else 1.0
    return precision, recall

"""Owner git remote ``/git/notes.git`` and the notes web viewer (PLAN M4; ARCH §8.1, §8.4;
ADR 0050).

The server stays canonical: the owner's Obsidian is a clone (Obsidian Git plugin) that
pushes over git smart HTTP with a static token holding exactly the ``git`` scope. Every
push passes ``PreReceive.check`` before any ref moves, then the index is rebuilt.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

GIT_PATH = "/git/notes.git"
GIT_SCOPE = "git"  # static token scope; only alone (contracts.scopes.validate_grant)
ALLOWED_REF = "refs/heads/main"
ZERO_SHA = "0" * 40
PUSH_MAX_BYTES = 50 * 1024 * 1024  # whole pack
NOTE_MAX_BYTES = 5 * 1024 * 1024  # one blob
# Paths a push may never touch: permissions are panel-only (ARCH §8.2).
PROTECTED_PREFIXES: tuple[str, ...] = (".selfmcp/", ".git/", ".gitattributes", ".gitmodules")

RejectCode = Literal[
    "ref_not_allowed",   # anything but refs/heads/main (tags, other branches)
    "delete",            # deleting main
    "non_fast_forward",  # server is canonical: pull first
    "protected_path",    # .selfmcp/**, .gitmodules, ...
    "bad_path",          # path validator (ARCH §8.2): .., dot-components, reserved names
    "too_large",
    "symlink",           # mode 120000 / gitlinks 160000
    # Reserved, not emitted yet: write: none / Private/ etc. for the owner token is still
    # none. Kept in the contract so adding the check later is not a breaking change.
    "permission",
]


@dataclass(frozen=True)
class RefUpdate:
    old: str
    new: str
    ref: str

    @property
    def is_delete(self) -> bool:
        return self.new == ZERO_SHA

    @property
    def is_create(self) -> bool:
        return self.old == ZERO_SHA


@dataclass(frozen=True)
class PushReject:
    code: RejectCode
    detail: str = ""  # path or ref, never file content


@dataclass(frozen=True)
class PushVerdict:
    rejects: tuple[PushReject, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return not self.rejects

    def message(self) -> str:
        """What git prints to the owner (``remote: ...``)."""
        if self.ok:
            return "ok"
        return "\n".join(f"rejected: {r.code} {r.detail}".rstrip() for r in self.rejects)


def check_ref(update: RefUpdate) -> PushReject | None:
    """The ref-level part of the rule (pure); content checks need the repository."""
    if update.ref != ALLOWED_REF:
        return PushReject("ref_not_allowed", update.ref)
    if update.is_delete:
        return PushReject("delete", update.ref)
    return None


def protected(path: str) -> bool:
    return any(path == p.rstrip("/") or path.startswith(p) for p in PROTECTED_PREFIXES)


class PreReceive(Protocol):
    """WS-Files: runs inside the ``git http-backend`` request, before refs move."""

    async def check(self, updates: Sequence[RefUpdate]) -> PushVerdict: ...


ViewerAction = Literal["view", "edit", "history", "revert"]
VIEWER_PREFIX = "/notes/"  # panel session only; panel CSP applies (ARCH §8.4)

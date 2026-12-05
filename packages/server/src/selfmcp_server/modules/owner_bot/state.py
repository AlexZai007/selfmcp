"""What the owner bot remembers (ADR 0102): the bound chat, the update offset, the owner's
"Telegram is enough" choice per class of action, the pushed messages and the one-time
values (binding code, button refs). One owner-only JSON file, ``<data>/panel/telegram.json``
(0600); memory with fakes. The bot token is never here: it lives in the vault."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

Choice = Literal["telegram", "factor"]

# class -> approval actions it covers. Lowering permissions and vault edits keep a
# passkey or code by default (owner decision 2026-12-05).
CLASSES: dict[str, tuple[str, ...]] = {
    "send": ("draft.approve",),
    "reveal": ("vault.reveal", "vault.totp"),
    "mcp": ("connector.install", "connector.update", "egress.widen", "connector.remove"),
    "notes": ("notes.delete",),
    "vault_edit": ("vault.edit", "vault.delete"),
    "permissions": ("permissions.lower",),
}
DEFAULTS: dict[str, Choice] = {"send": "telegram", "reveal": "telegram", "mcp": "telegram",
                               "notes": "telegram", "vault_edit": "factor",
                               "permissions": "factor"}
ACTION_CLASS = {a: c for c, acts in CLASSES.items() for a in acts}


def class_of(action: str) -> str | None:
    return ACTION_CLASS.get(action)


@dataclass
class BotState:
    bot_id: int | None = None
    username: str = ""
    chat_id: int | None = None
    offset: int = 0
    classes: dict[str, str] = field(default_factory=dict)
    # binding: sha256 of the one-time code, expiry (unix s), wrong codes per sender
    code_hash: str = ""
    code_exp: float = 0.0
    wrong: dict[str, int] = field(default_factory=dict)
    # item id -> {"mid": message id, "ref": button ref, "exp": buttons expire (unix s),
    #             "state": "open" | "stale" | "closed", "at": pushed (unix s)}
    pushed: dict[str, dict[str, Any]] = field(default_factory=dict)
    # button ref -> {"item": item id, "exp": unix s}; used refs -> expiry (single use)
    refs: dict[str, dict[str, Any]] = field(default_factory=dict)
    used: dict[str, float] = field(default_factory=dict)
    last_error: str = ""

    @property
    def connected(self) -> bool:
        return self.bot_id is not None

    @property
    def bound(self) -> bool:
        return self.bot_id is not None and self.chat_id is not None

    def choice(self, cls: str) -> Choice:
        got = self.classes.get(cls)
        return got if got in ("telegram", "factor") else DEFAULTS.get(cls, "factor")  # type: ignore[return-value]

    def table(self) -> dict[str, Choice]:
        return {c: self.choice(c) for c in CLASSES}

    def telegram_enough(self, action: str) -> bool:
        cls = class_of(action)
        return cls is not None and self.choice(cls) == "telegram"

    @classmethod
    def from_json(cls, d: Any) -> BotState:
        if not isinstance(d, Mapping):
            return cls()
        out = cls()
        for k, v in d.items():
            if k in out.__dataclass_fields__:
                setattr(out, k, v)
        return out


def lowers(old: Mapping[str, str], new: Mapping[str, str]) -> list[str]:
    """Classes that go from "needs passkey or code" to "Telegram is enough"."""
    return [c for c in CLASSES if old.get(c) == "factor" and new.get(c) == "telegram"]


class StateStore:
    """Atomic 0600 writes; ``path=None`` keeps it in memory (fakes, tests)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._mem = BotState()
        self._lock = threading.Lock()

    @classmethod
    def for_data_dir(cls, data_dir: Path) -> StateStore:
        return cls(data_dir / "panel" / "telegram.json")

    def load(self) -> BotState:
        if self.path is None:
            return self._mem
        try:
            return BotState.from_json(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return BotState()

    def save(self, st: BotState) -> None:
        if self.path is None:
            self._mem = st
            return
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tg-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(asdict(st), f, indent=1, sort_keys=True)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                os.unlink(tmp)
                raise

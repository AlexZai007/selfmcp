"""Per-device and per-client MCP access (ADR 0099): "phone: no Telegram".

One owner-only JSON file ``<data>/panel/access.json`` (0600) maps a subject
(``device:<uuid>`` or ``client:<connection uuid>``) to ``{upstream id: mode}`` with mode
``off`` (hidden and uncallable), ``read`` (read tools only) or ``nosend`` (no send tools).
A missing entry means ``on``. The auth layer copies the matching rules into
``Principal.upstream_modes`` on every request, so a change applies at once, without the
client reconnecting. When a device rule and a client rule both name an MCP, the more
restrictive one wins. Guests are never affected (they have their own grants).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from selfmcp_core.contracts.scopes import ACCESS_MODES

MODES = tuple(m for m in ACCESS_MODES if m != "on")
MAX_SUBJECTS, MAX_RULES = 500, 200

Rules = dict[str, dict[str, str]]


def device_key(device_id: UUID | str) -> str:
    return f"device:{device_id}"


def client_key(connection_id: UUID | str) -> str:
    return f"client:{connection_id}"


def _clean(d: Any) -> Rules:
    out: Rules = {}
    if not isinstance(d, Mapping):
        return out
    for subj, per in list(d.items())[:MAX_SUBJECTS]:
        if not (isinstance(subj, str) and subj.startswith(("device:", "client:"))
                and isinstance(per, Mapping)):
            continue
        got = {str(u): str(m) for u, m in list(per.items())[:MAX_RULES]
               if isinstance(u, str) and u and m in MODES}
        if got:
            out[subj] = got
    return out


class AccessRules:
    """The store. Reads are cached by file mtime; writes are atomic, 0600. ``path`` None
    keeps the rules in memory (tests, fakes mode)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._cache: tuple[tuple[int, int, int], Rules] | None = None
        self._mem: Rules = {}

    @classmethod
    def for_data_dir(cls, data_dir: Path) -> AccessRules:
        return cls(data_dir / "panel" / "access.json")

    def all(self) -> Rules:
        if self.path is None:
            return {k: dict(v) for k, v in self._mem.items()}
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return {}
        if self._cache is not None and self._cache[0] == stamp:
            return {k: dict(v) for k, v in self._cache[1].items()}
        try:
            rules = _clean(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            rules = {}  # an unreadable file restricts nothing it cannot read
        self._cache = (stamp, rules)
        return {k: dict(v) for k, v in rules.items()}

    def of(self, subject: str) -> dict[str, str]:
        return self.all().get(subject, {})

    def set_mode(self, subject: str, upstream: str, mode: str) -> None:
        """``mode`` "on" removes the rule."""
        if mode not in ACCESS_MODES or not upstream:
            raise ValueError("unknown access mode")
        with self._lock:
            rules = self.all()
            per = rules.setdefault(subject, {})
            if mode == "on":
                per.pop(upstream, None)
            else:
                per[upstream] = mode
            if not per:
                rules.pop(subject, None)
            self._write(_clean(rules))

    def drop(self, subject: str) -> None:
        with self._lock:
            rules = self.all()
            if rules.pop(subject, None) is not None:
                self._write(rules)

    def modes_for(self, device_id: UUID | None,
                  connection_id: UUID | None) -> tuple[tuple[str, str], ...]:
        """What goes into ``Principal.upstream_modes`` for this credential."""
        rules = self.all()
        out: list[tuple[str, str]] = []
        for subj in ((device_key(device_id) if device_id else None),
                     (client_key(connection_id) if connection_id else None)):
            if subj and subj in rules:
                out += sorted(rules[subj].items())
        return tuple(out)

    def _write(self, rules: Rules) -> None:
        if self.path is None:
            self._mem = rules
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".access.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rules, f, indent=1, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self._cache = None

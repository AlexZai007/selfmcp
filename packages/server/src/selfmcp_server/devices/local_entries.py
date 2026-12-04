"""How each device runs its local MCPs, so the owner can move one to the server later
(ADR 0085).

The installer sends, per device, the client-config entries it kept on the computer and
that *could* run on a server (``movable``), **without values**: command, arguments, the
names of environment variables and headers, a URL without credentials; an entry that
cannot run on a server is only marked ``{"fixed": true}``. Nothing secret shaped is
accepted. The panel's Devices screen turns one entry back into a config snippet
and runs it through the normal paste -> review path with ``to_server=True``; secret slots
then come up empty and the owner fills them on the setup page.

Stored as one owner-only JSON file under the data directory (like connector drafts).
Entries are display and input data, never permissions.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from selfmcp_core.connectors.secretscan import secret_value_reason, split_url
from selfmcp_core.contracts.devices import safe_fact_value

FILE_NAME = "local_mcps.json"
MAX_ENTRIES = 64
MAX_ARGS = 64
MAX_STR = 400
_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_HEADER = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_TYPES = frozenset({"stdio", "http", "sse", "streamable-http"})
_DRAFT_ID = re.compile(r"^d_[A-Za-z0-9_-]{1,40}$")
MOVED = "_moved"  # top-level key: {device_id: {name: draft_id}} ("move to the server" done)
# one lock per file for every store instance in this process (setup API and panel each
# build their own instance)
_LOCKS: dict[Path, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = path.resolve()
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


class EntryRefused(ValueError):
    """Plain text naming the field, never the value."""


def _text(v: object, what: str) -> str:
    if not isinstance(v, str) or not v or len(v) > MAX_STR or "\n" in v:
        raise EntryRefused(f"{what}: one line of at most {MAX_STR} characters")
    if secret_value_reason(v) is not None:
        raise EntryRefused(f"{what}: looks like a secret; values are never sent")
    return v


def clean_entry(raw: object) -> dict[str, Any]:
    """Validate one entry (the wire shape). Raises ``EntryRefused``."""
    if not isinstance(raw, Mapping):
        raise EntryRefused("an entry must be an object")
    if raw.get("fixed") is True:  # cannot run on a server: nothing about it is sent
        if set(raw) != {"fixed"}:
            raise EntryRefused("a fixed entry carries nothing else")
        return {"fixed": True}
    out: dict[str, Any] = {}
    if raw.get("command") is not None:
        out["command"] = _text(raw["command"], "command")
    if raw.get("url") is not None:
        url = _text(raw["url"], "url")
        if split_url(url)[1]:
            raise EntryRefused("url: carries credentials")
        out["url"] = url
    if ("command" in out) == ("url" in out):
        raise EntryRefused("an entry has a command or a url")
    args = raw.get("args") or []
    if not isinstance(args, list) or len(args) > MAX_ARGS:
        raise EntryRefused(f"args: a list of at most {MAX_ARGS}")
    out["args"] = [_text(a, f"args[{i}]") for i, a in enumerate(args)]
    for key, pat in (("env", _ENV), ("headers", _HEADER)):
        names = raw.get(key) or []
        if not isinstance(names, list) or len(names) > MAX_ARGS or not all(
                isinstance(n, str) and pat.match(n) for n in names):
            raise EntryRefused(f"{key}: a list of names (values are never sent)")
        out[key] = sorted(set(names))
    t = raw.get("type")
    if t is not None:
        if t not in _TYPES:
            raise EntryRefused("type: unknown transport")
        out["type"] = t
    return out


def snippet(name: str, entry: Mapping[str, Any]) -> str:
    """The entry as a client-config snippet for ``ReviewBackend.paste`` (empty values)."""
    body: dict[str, Any] = {}
    if entry.get("url"):
        body["url"] = entry["url"]
        if entry.get("type"):
            body["type"] = entry["type"]
        if entry.get("headers"):
            body["headers"] = {h: "" for h in entry["headers"]}
    else:
        body["command"] = entry["command"]
        if entry.get("args"):
            body["args"] = list(entry["args"])
    if entry.get("env"):
        body["env"] = {n: "" for n in entry["env"]}
    return json.dumps({"mcpServers": {name: body}})


class LocalEntryStore:
    """``{device_id: {name: entry}}`` in ``<data>/devices/local_mcps.json`` (0600)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = _lock_for(root / FILE_NAME)

    @classmethod
    def for_data_dir(cls, data_dir: Path) -> LocalEntryStore:
        return cls(data_dir / "devices")

    @property
    def path(self) -> Path:
        return self.root / FILE_NAME

    def _load(self) -> dict[str, dict[str, dict[str, Any]]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".local_mcps.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, sort_keys=True)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)  # our own temp file, never user data
            raise

    def put(self, device_id: UUID, entries: Mapping[str, object]) -> tuple[int, int]:
        """Replace this device's entries. Returns (accepted, refused); a refused entry is
        dropped alone, its value never echoed."""
        if len(entries) > MAX_ENTRIES:
            raise EntryRefused(f"at most {MAX_ENTRIES} local MCPs per device")
        good: dict[str, dict[str, Any]] = {}
        refused = 0
        for name, raw in entries.items():
            if not safe_fact_value(name):
                refused += 1
                continue
            try:
                good[name] = clean_entry(raw)
            except EntryRefused:
                refused += 1
        with self._lock:
            data = self._load()
            data[str(device_id)] = good
            self._save(data)
        return len(good), refused

    def get(self, device_id: UUID) -> dict[str, dict[str, Any]]:
        got = self._load().get(str(device_id)) or {}
        if not isinstance(got, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for name, raw in got.items():  # checked again on read: the file is not trusted
            if not safe_fact_value(name):
                continue
            try:
                out[name] = clean_entry(raw)
            except EntryRefused:
                continue
        return out

    def forget(self, device_id: UUID, name: str) -> None:
        with self._lock:
            data = self._load()
            mine = data.get(str(device_id)) or {}
            if name in mine:
                del mine[name]
                data[str(device_id)] = mine
                self._save(data)

    # ---- "move to the server" done: the draft it made (ADR 0085)
    def mark_moved(self, device_id: UUID, name: str, draft_id: str) -> None:
        if not _DRAFT_ID.match(draft_id) or not safe_fact_value(name):
            return
        with self._lock:
            data: dict[str, Any] = self._load()
            raw = data.get(MOVED)
            moved: dict[str, Any] = raw if isinstance(raw, dict) else {}
            got = moved.get(str(device_id))
            mine: dict[str, Any] = got if isinstance(got, dict) else {}
            mine[name] = draft_id
            moved[str(device_id)] = mine
            data[MOVED] = moved
            self._save(data)

    def moved(self, device_id: UUID) -> dict[str, str]:
        moved = self._load().get(MOVED)
        mine = moved.get(str(device_id)) if isinstance(moved, dict) else None
        if not isinstance(mine, dict):
            return {}
        return {n: d for n, d in mine.items()
                if safe_fact_value(n) and isinstance(d, str) and _DRAFT_ID.match(d)}

    def drop_device(self, device_id: UUID) -> None:
        """A revoked device: its entries and move markers go (server-side copies of
        what the installer sent, not user data)."""
        with self._lock:
            data = self._load()
            changed = data.pop(str(device_id), None) is not None
            moved = data.get(MOVED)
            if isinstance(moved, dict) and moved.pop(str(device_id), None) is not None:
                changed = True
            if changed:
                self._save(data)

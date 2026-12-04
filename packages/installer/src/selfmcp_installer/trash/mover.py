"""Move files to the OS Trash, one checked file at a time (ARCH §13.7).

``send2trash`` is the only way installer code removes a local file (a test forbids
``os.remove``/``unlink``/``rmtree``/``rmdir`` everywhere else). Right before each move:

- the file is still a regular file, not a hard exclude, not a project ``.mcp.json``, not
  inside ``~/.selfmcp``, and its SHA-256 still equals the one the server confirmed;
- its real path (every link and junction resolved, parents included) is under the real
  path of its content root, and not in ``~/.claude/projects`` outside a ``memory``
  folder (``paths.content``): a symlinked skill folder never sends its target away;
- the OS probe says the Trash will keep it (Windows: drive type, Recycle Bin present,
  not "delete right away", fits the bin's size; see ``recycle.py``).

Otherwise the file is skipped with a plain reason. After the move the file must be gone
from its folder, or it counts as skipped. Every outcome is appended to
``~/.selfmcp/trash-log.jsonl`` (path, size, SHA-256, sync root, result; never content).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.paths.content import NEVER_NAMES, content_root, outside_reason
from selfmcp_installer.paths.host import long_path, os_open_path
from selfmcp_installer.paths.tables import excluded_by, sync_root_of
from selfmcp_installer.trash.groups import GroupItem, sha256_file
from selfmcp_installer.trash.recycle import TrashProbe

LOG_NAME = "trash-log.jsonl"
SYNC_WARNING = {
    "icloud": "These files are in iCloud Drive: moving them to the Trash also moves them to "
              "the Trash on your other Apple devices.",
    "onedrive": "These files are in OneDrive: moving them to the Recycle Bin also removes "
                "them from OneDrive on your other devices (they stay in the OneDrive "
                "recycle bin for a while).",
}


class TrashBackend(Protocol):
    def send(self, path: str) -> None: ...


class Send2TrashBackend:
    """``send2trash``: Finder Trash on macOS, Recycle Bin on Windows (undo-able move)."""

    def send(self, path: str) -> None:
        from send2trash import send2trash

        send2trash(path)


@dataclass
class MoveReport:
    moved: list[Path] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Mover:
    os_name: OsName
    env: Mapping[str, str]
    selfmcp_dir: Path
    probe: TrashProbe
    backend: TrashBackend = field(default_factory=Send2TrashBackend)
    vaults: Mapping[str, Path] = field(default_factory=dict)  # vault roots (set by phase)

    @property
    def log_path(self) -> Path:
        return self.selfmcp_dir / LOG_NAME

    def _log(self, group: str, item: GroupItem, result: str, sync: str | None) -> None:
        self.selfmcp_dir.mkdir(parents=True, exist_ok=True)
        row = {"ts": datetime.now(UTC).isoformat(), "group": group, "path": str(item.path),
               "bytes": item.bytes, "sha256": item.sha256, "sync": sync, "result": result}
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def refusal(self, item: GroupItem) -> str | None:
        try:
            return self._refusal(item)
        except OSError as e:  # unreadable, locked, gone: keep it and go on with the rest
            return f"could not be checked ({type(e).__name__}); kept"

    def _refusal(self, item: GroupItem) -> str | None:
        p = item.path
        if not item.intact:
            return item.reason or "not confirmed on the server"
        lp = Path(os_open_path(p, self.os_name))  # every OS check uses the long form
        if lp.is_symlink() or not lp.is_file():
            return "no longer a regular file"
        if p.name.lower() in NEVER_NAMES:
            return "client or project config files are never trashed"
        if p.is_relative_to(self.selfmcp_dir) or \
                excluded_by(p, self.os_name, self.env) is not None:
            return "excluded from the migration"
        # the root is derived again from the path (never taken from the item), so a
        # stale or forged item cannot widen it; ``self.vaults`` is the phase's vault list
        g = content_root(p, self.os_name, self.env, self.vaults)
        if g is None or not p.is_relative_to(g[2]) or \
                (item.root is not None and item.root != g[2]):
            return "not inside a known content folder"
        root = g[2]
        why = outside_reason(p, root, self.os_name, self.env)
        if why is not None:
            return why
        if sha256_file(lp) != item.sha256:
            return "changed since the upload"
        chk = self.probe.check(str(lp), lp.stat().st_size)
        return None if chk.ok else chk.reason or "the Trash cannot take it"

    def move(self, group: str, items: Sequence[GroupItem]) -> MoveReport:
        rep = MoveReport()
        warned: set[str] = set()
        for item in items:
            sync = sync_root_of(item.path, self.os_name, self.env)
            reason = self.refusal(item)
            if reason is None:
                target = long_path(str(item.path), self.os_name)
                try:
                    self.backend.send(target)
                except OSError as e:
                    reason = f"the OS refused the move ({type(e).__name__})"
                else:
                    try:
                        still = os.path.lexists(target)
                    except OSError:
                        still = True
                    if still:
                        reason = "the OS did not move it"
            if reason is None:
                rep.moved.append(item.path)
                self._log(group, item, "trashed", sync)
                if sync and sync not in warned:
                    warned.add(sync)
                    rep.warnings.append(SYNC_WARNING[sync])
            else:
                rep.skipped.append((item.path, reason))
                self._log(group, item, f"kept: {reason}", sync)
        return rep

""""Make SelfMCP your AI's memory": the cleanup choice for ``~/.claude/CLAUDE.md`` and
Codex ``AGENTS.md`` (owner review 2026-12-06).

The installer already uploaded the file to the server (notes ``imported/...``). This
choice rewrites the local file to one short, marked block that tells the AI it has
``self``: the second brain on the server is its main memory and notes, its profile and
old instructions are read from there, new facts are written there, and ``search_tools``
comes before "I can't". The old file is copied first to
``~/.selfmcp/backups/instructions-<time>/<name>.orig`` and recorded in
``~/.selfmcp/instructions.json``; ``restore_all`` (run by ``rollback-clients``) puts it
back unless the owner edited the file since. Nothing is deleted.

The block sits between ``BEGIN`` and ``END`` so a later install can update it and the
owner can remove it by hand.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

BEGIN = "<!-- selfmcp:begin (managed by SelfMCP; delete this block to undo) -->"
END = "<!-- selfmcp:end -->"
RECORD = "instructions.json"
App = Literal["claude_code", "codex"]
NOTE_PATH = {"claude_code": "imported/home/claude/CLAUDE.md",
             "codex": "imported/codex/AGENTS.md"}
FILE_NAME = {"claude_code": "CLAUDE.md", "codex": "AGENTS.md"}


def block(app: App) -> str:
    """The text the AI reads (short; every line is an instruction)."""
    old = NOTE_PATH[app]
    return "\n".join([
        BEGIN,
        "# Your memory is SelfMCP (`self`)",
        "",
        "You are connected to `self`, the owner's own server. It is your main memory.",
        "",
        "- At the start of a conversation about the owner, call `overview` on `self`: "
        "it returns who they are, their profile and what is connected.",
        f"- The owner's own instructions follow this block (a copy is in `self` notes at "
        f"`{old}`). Follow them; where they say to keep memory in local files, use "
        "`self` instead.",
        "- Notes are the second brain: look things up with `notes_search` before you "
        "ask the owner.",
        "- When you learn a lasting fact about the owner, their work or their "
        "preferences, save it with `notes_write`. Do not keep memory in local files.",
        "- Before you say you cannot do something, call `search_tools` on `self`. The "
        "tool you need is often there.",
        END,
    ])


def file_text(app: App, current: str) -> str:
    """The new file: the block on top and the owner's own text kept below it, so the AI
    still has its rules when the server is out of reach; a file that already has a block
    gets it swapped in place (a second install updates it, keeping the owner's lines)."""
    if BEGIN in current and END in current:
        head, _, rest = current.partition(BEGIN)
        _, _, tail = rest.partition(END)
        return head + block(app) + tail
    return block(app) + ("\n\n" + current.lstrip("\n") if current.strip() else "\n")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Adopted:
    path: Path
    backup: Path


def _write(path: Path, text: str, mode: int | None = None) -> None:
    tmp = path.with_name(f".selfmcp-{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode or 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def _records(selfmcp_dir: Path) -> list[dict[str, str]]:
    try:
        data = json.loads((selfmcp_dir / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def adopt(path: Path, app: App, selfmcp_dir: Path,
          now: datetime | None = None) -> Adopted:
    """Back up ``path``, then rewrite it to the SelfMCP block. Raises ``OSError``."""
    current = path.read_text(encoding="utf-8")
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    folder = selfmcp_dir / "backups" / f"instructions-{stamp}"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = folder / f"{FILE_NAME[app]}.orig"
    _write(backup, current)
    new = file_text(app, current)
    _write(path, new, path.stat().st_mode & 0o777)
    rows = [r for r in _records(selfmcp_dir) if r.get("path") != str(path)]
    rows.append({"path": str(path), "app": app, "backup": str(backup),
                 "written_sha256": _sha(new), "at": stamp})
    _write(selfmcp_dir / RECORD, json.dumps(rows, indent=1) + "\n")
    return Adopted(path, backup)


def restore_all(selfmcp_dir: Path) -> list[str]:
    """Put every rewritten instructions file back from its backup. A file the owner
    changed since is left as it is (reported, with where the old copy is)."""
    out: list[str] = []
    keep: list[dict[str, str]] = []
    for r in _records(selfmcp_dir):
        path, backup = Path(r.get("path", "")), Path(r.get("backup", ""))
        try:
            now = path.read_text(encoding="utf-8") if path.is_file() else ""
            if now and _sha(now) != r.get("written_sha256"):
                out.append(f"{path} changed after the install, so it was left as it is; "
                           f"the old copy is {backup}")
                keep.append(r)
                continue
            mode = path.stat().st_mode & 0o777 if path.is_file() else 0o644
            _write(path, backup.read_text(encoding="utf-8"), mode)
            out.append(f"{path.name} restored from {backup}")
        except OSError as e:
            out.append(f"could not restore {path}: {e.strerror or e}; the old copy is "
                       f"{backup}")
            keep.append(r)
    if out:
        _write(selfmcp_dir / RECORD, json.dumps(keep, indent=1) + "\n")
    return out

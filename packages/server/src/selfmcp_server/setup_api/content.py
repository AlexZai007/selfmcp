"""Where an installer upload lands, and the manifest that proves it (ADR 0071).

The installer names every file by its logical path (``vaults/<vault>/...``,
``home/.claude/CLAUDE.md``, ``home/.claude/skills/<name>/SKILL.md``, ...). Here:

- ``vaults/<vault>/<rest>`` → notes ``<vault>/<rest>`` (notes and their images);
- ``.../skills/<name>/<rest>`` → the skills folder ``<name>/<rest>``, unless a skill of
  that name with other content is already there, or the file there changed since this
  installer wrote it (the owner edited it): then it goes to notes, below, and the
  owner's copy is left as it is (skills have no history to undo an overwrite);
- anything else (CLAUDE.md, agents, commands, memory, AGENTS.md) → notes
  ``imported/<path>``.

Hidden path parts lose their leading dots (``.claude`` → ``claude``): notes never hold
hidden names. The manifest re-reads each stored file and hashes what is on disk now, so
phase 9 compares the installer's bytes with what the server really keeps.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

MAX_PATH = 1024
_SKILL = re.compile(r"^(?:[^/]+/)*skills/([^/]+)/(.+)$")
_SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
IMPORTED = "imported"
AUTHOR = "SelfMCP installer <installer@selfmcp.invalid>"


class ContentRefused(ValueError):
    """Plain reason for the installer."""


@dataclass(frozen=True)
class Placement:
    where: Literal["notes", "skills"]
    path: str


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def clean_path(server_path: object) -> list[str]:
    if not isinstance(server_path, str) or not server_path or len(server_path) > MAX_PATH:
        raise ContentRefused("a file path is missing or too long")
    if "\\" in server_path or "\x00" in server_path or server_path.startswith("/"):
        raise ContentRefused(f"not a relative path: {server_path[:80]!r}")
    parts = server_path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ContentRefused(f"not a clean path: {server_path[:80]!r}")
    return parts


def _visible(parts: list[str]) -> list[str]:
    out = [p.lstrip(".") for p in parts]
    if any(not p for p in out):
        raise ContentRefused("a path part is only dots")
    return out


def place(server_path: str) -> Placement:
    parts = clean_path(server_path)
    if parts[0] == "vaults" and len(parts) >= 3:
        return Placement("notes", "/".join(_visible(parts[1:])))
    m = _SKILL.match(server_path)
    if m is not None and parts[0] != "vaults" and _SKILL_NAME.match(m.group(1)):
        return Placement("skills", "/".join([m.group(1), *_visible(m.group(2).split("/"))]))
    return Placement("notes", "/".join([IMPORTED, *_visible(parts)]))


class SkillFolder:
    """Files under the skills root (``DiskSkillStore`` picks them up on its next scan)."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _full(self, rel: str) -> Path:
        full = self.root / rel
        base = self.root.resolve()
        if not full.resolve().is_relative_to(base):
            raise ContentRefused("a skill file would land outside the skills folder")
        return full

    def read(self, rel: str) -> bytes | None:
        try:
            full = self._full(rel)
        except ContentRefused:
            return None
        return full.read_bytes() if full.is_file() and not full.is_symlink() else None

    def write(self, rel: str, data: bytes) -> bytes:
        full = self._full(rel)
        full.parent.mkdir(parents=True, exist_ok=True)
        tmp = full.with_name(f".{full.name}.{secrets.token_hex(4)}.tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, full)
        return full.read_bytes()


class ContentStore:
    """Installer uploads into notes and skills; ``uploads`` (from the setup store) maps
    ``server_path -> {"where", "path"}`` of what this server accepted."""

    def __init__(self, notes: Any, skills: SkillFolder | None) -> None:
        self.notes, self.skills = notes, skills

    async def _skill_free(self, placement: Placement, mine: Mapping[str, Any]) -> bool:
        """A skill folder is ours to fill when it does not exist yet, or when this
        installer created it."""
        if self.skills is None:
            return False
        name = placement.path.split("/", 1)[0]
        if not (self.skills.root / name).exists():
            return True
        return any(r.get("where") == "skills" and str(r.get("path", "")).split("/", 1)[0]
                   == name for r in mine.values())

    def _overwrites_edit(self, server_path: str, placement: Placement,
                         mine: Mapping[str, Any]) -> bool:
        """A file is at the target and it is not exactly what this installer put there."""
        assert self.skills is not None
        now = self.skills.read(placement.path)
        if now is None:
            return (self.skills.root / placement.path).exists()  # a folder, a link
        rec = mine.get(server_path) or {}
        return not (rec.get("where") == "skills" and rec.get("path") == placement.path
                    and rec.get("sha256") == sha256(now))

    async def put(self, server_path: str, data: bytes,
                  mine: Mapping[str, Any]) -> tuple[Placement, str]:
        placement = place(server_path)
        if placement.where == "skills" and (
                not await self._skill_free(placement, mine)
                or self._overwrites_edit(server_path, placement, mine)):
            placement = Placement("notes", "/".join([IMPORTED, *_visible(
                clean_path(server_path))]))
        if placement.where == "skills":
            assert self.skills is not None
            stored = self.skills.write(placement.path, data)
            return placement, sha256(stored)
        if self.notes is None:
            raise ContentRefused("this server has no notes module")
        from selfmcp_server.modules.notes import NotesError

        try:
            rel, stored = await self.notes.import_file(
                placement.path, data, author=AUTHOR,
                message=f"installer import: {placement.path}")
        except NotesError as e:
            raise ContentRefused(f"{server_path[:120]}: {e}") from None
        return Placement("notes", rel), sha256(stored)

    async def stored_sha256(self, placement: Mapping[str, Any]) -> str | None:
        where, path = placement.get("where"), str(placement.get("path") or "")
        data: bytes | None = None
        if where == "skills" and self.skills is not None:
            data = self.skills.read(path)
        elif where == "notes" and self.notes is not None:
            data = await self.notes.read_stored(path)
        return None if data is None else sha256(data)

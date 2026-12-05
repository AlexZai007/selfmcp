"""What the owner does to notes from the panel (ARCH §8.4).

The owner is the human, signed in to the panel: ``permissions.yaml`` limits AI clients and
links, not the owner, so the viewer shows every note (marking the ones AI clients cannot
read) and edits any note. Every change is still one git commit, made under the notes
module's single-writer lock with the same path validator; the search index catches up
from the moved HEAD (``NotesService`` rebuilds on the next search).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from selfmcp_server.modules.notes.git import COMMITTER_EMAIL, Commit, GitError
from selfmcp_server.modules.notes.paths import PathError, is_visible_name
from selfmcp_server.modules.notes.service import TEXT_SUFFIXES, NotesService
from selfmcp_server.modules.notes_web.push_log import PushLog

PANEL_AUTHOR = f"owner via panel <{COMMITTER_EMAIL}>"
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


class OwnerOpError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code  # invalid_path | not_found | exists | conflict | too_large | ...


@dataclass(frozen=True)
class Entry:
    path: str
    name: str
    is_dir: bool
    ai_hidden: bool  # ``read: none`` for every AI client


@dataclass(frozen=True)
class NoteText:
    path: str
    text: str
    version: str  # sha256 of the bytes shown (stale-edit check)
    ai_hidden: bool


def version_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


class OwnerNotes:
    def __init__(self, service: NotesService, *, push_log: PushLog | None = None) -> None:
        self.s = service
        self.push_log = push_log  # commits pushed over git: author label from the server

    def _label(self, c: Commit) -> Commit:
        if self.push_log is None:
            return c
        return replace(c, author=self.push_log.label(c.sha, c.author))

    async def _ready(self) -> Any:
        await self.s.start()
        return self.s.permissions.get()

    def _norm(self, raw: str, *, allow_root: bool = False) -> str:
        try:
            return self.s.validator.normalize(raw, allow_root=allow_root)
        except PathError as exc:
            raise OwnerOpError("invalid_path") from exc

    def _fs(self, rel: str) -> Path:
        try:
            return self.s.validator.resolve(rel)
        except PathError as exc:
            raise OwnerOpError("invalid_path") from exc

    def _note(self, raw: str) -> str:
        rel = self._norm(raw)
        name = PurePosixPath(rel).name
        if "." not in name:
            rel += ".md"
        elif not rel.lower().endswith(TEXT_SUFFIXES):
            raise OwnerOpError("not_text")
        return rel

    # ---- reads
    async def tree(self, folder: str = "") -> list[Entry]:
        perms = await self._ready()
        rel = self._norm(folder, allow_root=True)
        full = self._fs(rel) if rel else self.s.root
        if not full.is_dir():
            raise OwnerOpError("not_found")

        def walk() -> list[Entry]:
            out = []
            for child in sorted(full.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                if not is_visible_name(child.name) or child.is_symlink():
                    continue
                if not child.is_dir() and not child.name.lower().endswith(TEXT_SUFFIXES):
                    continue
                path = f"{rel}/{child.name}" if rel else child.name
                out.append(Entry(path, child.name, child.is_dir(),
                                 not perms.readable_for_someone(path)))
            return out

        return await asyncio.to_thread(walk)

    async def read(self, raw: str) -> NoteText:
        perms = await self._ready()
        rel = self._note(raw)
        full = self._fs(rel)
        if not full.is_file():
            raise OwnerOpError("not_found")
        data = await asyncio.to_thread(full.read_bytes)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OwnerOpError("not_text") from exc
        return NoteText(rel, text, version_of(data), not perms.readable_for_someone(rel))

    async def backlinks(self, rel: str, limit: int = 50) -> list[str]:
        from selfmcp_server.modules.notes_web.render import is_backlink

        root = self.s.root

        def scan() -> list[str]:
            hits: list[str] = []
            for dirpath, dirnames, files in os.walk(root, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if is_visible_name(d))
                for name in sorted(files):
                    if not is_visible_name(name) or not name.lower().endswith(TEXT_SUFFIXES):
                        continue
                    full = Path(dirpath) / name
                    path = full.relative_to(root).as_posix()
                    if path == rel or full.is_symlink():
                        continue
                    try:
                        if full.stat().st_size > 1_000_000:
                            continue
                        text = full.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        continue
                    if is_backlink(text, rel):
                        hits.append(path)
                        if len(hits) >= limit:
                            return hits
            return hits

        return await asyncio.to_thread(scan)

    async def history(self, raw: str, limit: int = 30) -> list[Commit]:
        await self._ready()
        rel = self._norm(raw, allow_root=True)
        log = await self.s.git.log(rel or None, limit, follow=bool(rel) and not (
            self.s.root / rel).is_dir())
        return [self._label(c) for c in log]

    async def commit(self, sha: str) -> tuple[Commit, str]:
        await self._ready()
        if not _SHA.match(sha or ""):
            raise OwnerOpError("not_found")
        full = await self.s.git.resolve_commit(sha)
        if full is None:
            raise OwnerOpError("not_found")
        fmt = "%H%x1f%aI%x1f%an%x1f%s"
        head = (await self.s.git.run("show", "-s", f"--format={fmt}", full)).strip()
        sha_, at, author, subject = head.split("\x1f", 3)
        patch = await self.s.git.run("show", "--format=", "--patch", "--no-color",
                                     "--no-ext-diff", "--no-textconv", full)
        return (self._label(Commit(sha_, datetime.fromisoformat(at), author, subject)),
                patch[:400_000])

    # ---- writes (one commit each)
    async def write(self, raw: str, text: str, *, version: str | None,
                    create: bool = False) -> str | None:
        await self._ready()
        rel = self._note(raw)
        data = text.encode("utf-8")
        if len(data) > self.s.settings.max_write_bytes:
            raise OwnerOpError("too_large")
        async with self.s.lock:
            full = self._fs(rel)
            exists = full.exists()
            if create and exists:
                raise OwnerOpError("exists")
            if not create:
                if not full.is_file():
                    raise OwnerOpError("not_found")
                # an edit must say which bytes it replaces: no version = stale by default
                if not version or version_of(full.read_bytes()) != version:
                    raise OwnerOpError("conflict")  # changed since the editor opened
            before = full.read_bytes() if exists else None
            await asyncio.to_thread(self.s._atomic_write, full, data)
            try:
                return await self.s.git.commit_paths(
                    [rel], author=PANEL_AUTHOR,
                    message=f"panel edit: {rel}" if not create else f"panel create: {rel}")
            except GitError as exc:
                await self.s.git.unstage([rel])
                if before is None:
                    full.unlink(missing_ok=True)
                else:
                    await asyncio.to_thread(self.s._atomic_write, full, before)
                raise OwnerOpError("git_error") from exc

    async def delete(self, raw: str) -> str | None:
        """Delete one note as one commit; History -> revert brings it back (ADR 0095)."""
        await self._ready()
        rel = self._note(raw)
        async with self.s.lock:
            full = self._fs(rel)
            if not full.is_file():
                raise OwnerOpError("not_found")
            before = full.read_bytes()
            full.unlink()
            try:
                return await self.s.git.commit_paths([rel], author=PANEL_AUTHOR,
                                                     message=f"panel delete: {rel}")
            except GitError as exc:
                await self.s.git.unstage([rel])
                await asyncio.to_thread(self.s._atomic_write, full, before)
                raise OwnerOpError("git_error") from exc

    async def revert(self, sha: str) -> str | None:
        await self._ready()
        if not _SHA.match(sha or ""):
            raise OwnerOpError("not_found")
        async with self.s.lock:
            full = await self.s.git.resolve_commit(sha)
            if full is None:
                raise OwnerOpError("not_found")
            if len(await self.s.git.parents(full)) != 1:
                raise OwnerOpError("not_revertable")
            for rel in await self.s.git.changed_paths(full):
                try:
                    self.s.validator.normalize(rel)
                except PathError as exc:
                    raise OwnerOpError("not_revertable") from exc
            try:
                return await self.s.git.revert(full, author=PANEL_AUTHOR,
                                               message=f"panel revert: {full[:12]}")
            except GitError as exc:
                raise OwnerOpError("conflict") from exc


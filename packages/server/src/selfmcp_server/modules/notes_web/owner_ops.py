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
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from selfmcp_server.modules.notes.git import COMMITTER_EMAIL, Commit, GitError
from selfmcp_server.modules.notes.paths import PathError, is_visible_name
from selfmcp_server.modules.notes.service import (
    TEXT_SUFFIXES,
    NotesError,
    NotesService,
    folder_files,
    is_inside,
    remove_tree,
    restore_files,
)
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
    notes: int = 0  # folders: text notes inside, at any depth (ADR 0098; capped)


COUNT_CAP = 10000


def count_notes(folder: Path) -> int:
    """Visible text notes under ``folder`` (hidden names and symlinks skipped)."""
    n = 0
    stack = [folder]
    while stack and n < COUNT_CAP:
        for child in stack.pop().iterdir():
            if not is_visible_name(child.name) or child.is_symlink():
                continue
            if child.is_dir():
                stack.append(child)
            elif child.name.lower().endswith(TEXT_SUFFIXES):
                n += 1
    return n


@dataclass(frozen=True)
class NoteText:
    path: str
    text: str
    version: str  # sha256 of the bytes shown (stale-edit check)
    ai_hidden: bool


def version_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


NOTE_SCAN_MAX_BYTES = 1_000_000


def iter_notes(root: Path, folder: str = "") -> Iterator[tuple[str, str]]:
    """(path, text) of every visible UTF-8 text note under ``folder``, sorted; links,
    hidden names and notes over 1 MB are skipped."""
    base = root / folder if folder else root
    for dirpath, dirnames, files in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if is_visible_name(d))
        for name in sorted(files):
            if not is_visible_name(name) or not name.lower().endswith(TEXT_SUFFIXES):
                continue
            full = Path(dirpath) / name
            try:
                if full.is_symlink() or full.stat().st_size > NOTE_SCAN_MAX_BYTES:
                    continue
                text = full.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            yield full.relative_to(root).as_posix(), text


def iter_note_paths(root: Path) -> Iterator[str]:
    """Path of every visible text note, without reading it (for link resolution)."""
    for dirpath, dirnames, files in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if is_visible_name(d))
        for name in sorted(files):
            if is_visible_name(name) and name.lower().endswith(TEXT_SUFFIXES):
                yield (Path(dirpath) / name).relative_to(root).as_posix()


class OwnerNotes:
    def __init__(self, service: NotesService, *, push_log: PushLog | None = None,
                 on_moved: Callable[[list[tuple[str, str]]], Awaitable[None]] | None = None
                 ) -> None:
        self.s = service
        self.push_log = push_log  # commits pushed over git: author label from the server
        self.on_moved = on_moved  # carries guest provenance marks (M7) to the new paths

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
                                 not perms.readable_for_someone(path),
                                 count_notes(child) if child.is_dir() else 0))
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
        """Delete one note or folder as one commit; History -> revert brings it back
        (ADR 0095, ADR 0097)."""
        return await self.delete_many([raw])

    # ---- file manager (ADR 0097): folders, several items, one commit per action
    def _item(self, raw: str) -> tuple[str, bool]:
        """(stored path, is folder) of an existing note or folder; refuses the root."""
        rel = self._norm(raw)
        try:
            canon = self.s.validator.canonical(rel)
        except PathError as exc:
            raise OwnerOpError("invalid_path") from exc
        full = self._fs(canon)
        if full.is_dir():
            return canon, True
        note = self._note(raw)
        try:
            note = self.s.validator.canonical(note)
        except PathError as exc:
            raise OwnerOpError("invalid_path") from exc
        if not self._fs(note).is_file():
            raise OwnerOpError("not_found")
        return note, False

    def _files(self, rel: str) -> list[str]:
        try:
            return folder_files(self.s.root, rel)
        except NotesError as exc:
            raise OwnerOpError(exc.code) from exc

    @staticmethod
    def _may_leave(perms: Any, rel: str) -> None:
        """Append-only folders (``Inbox/``) never lose notes, not even from the panel."""
        if perms.append_only_at_or_under(rel):
            raise OwnerOpError("append_only")

    async def _commit(self, paths: list[str], message: str, undo: Any) -> str | None:
        try:
            return await self.s.git.commit_paths(paths, author=PANEL_AUTHOR, message=message)
        except GitError as exc:
            await self.s.git.unstage(paths)
            await asyncio.to_thread(undo)
            raise OwnerOpError("git_error") from exc

    async def mkdir(self, raw: str) -> str:
        """An empty folder on disk (git keeps no empty folders: it is committed with its
        first note)."""
        await self._ready()
        rel = self._norm(raw)
        async with self.s.lock:
            full = self._fs(rel)
            if full.exists():
                raise OwnerOpError("exists")
            await asyncio.to_thread(full.mkdir, parents=True)
        return rel

    async def delete_many(self, raws: list[str]) -> str | None:
        """Delete notes and folders as one commit (None when only empty folders went)."""
        perms = await self._ready()
        if not raws:
            raise OwnerOpError("nothing_selected")
        async with self.s.lock:
            items = [self._item(r) for r in dict.fromkeys(raws)]
            files: list[str] = []
            for rel, is_dir in items:
                self._may_leave(perms, rel)
                found = self._files(rel) if is_dir else [rel]
                files += [f for f in found if f not in files]
            snapshot = await asyncio.to_thread(
                lambda: {f: (self.s.root / f).read_bytes() for f in files})
            for rel, is_dir in items:
                await asyncio.to_thread(remove_tree, self.s.root, rel, [] if not is_dir
                                        else [f for f in files if is_inside(f, rel)])
                if not is_dir:
                    (self.s.root / rel).unlink(missing_ok=True)
            if not files:
                return None
            names = [rel + ("/" if d else "") for rel, d in items]
            what = names[0] if len(names) == 1 else f"{len(names)} items"
            if any(d for _, d in items):
                what += f" ({len(files)} files)"
            return await self._commit(files, f"panel delete: {what}",
                                      lambda: restore_files(self.s.root, snapshot))

    async def move_many(self, raws: list[str], dest: str) -> tuple[str | None,
                                                                    list[tuple[str, str]]]:
        """Move notes and folders into folder ``dest`` ('' = root), as one commit."""
        await self._ready()
        target = self._norm(dest, allow_root=True)
        if target:
            try:
                target = self.s.validator.canonical(target)
            except PathError as exc:
                raise OwnerOpError("invalid_path") from exc
            if (self.s.root / target).exists() and not self._fs(target).is_dir():
                raise OwnerOpError("not_a_folder")
        pairs = []
        for raw in dict.fromkeys(raws):
            name = PurePosixPath(self._norm(raw)).name
            pairs.append((raw, f"{target}/{name}" if target else name))
        return await self.move_pairs(pairs)

    async def rename(self, raw: str, new_name: str) -> tuple[str | None,
                                                            list[tuple[str, str]]]:
        """Rename in place; a note keeps its extension when the new name has none."""
        await self._ready()
        name = new_name.strip()
        if not name or "/" in name:
            raise OwnerOpError("bad_name")
        rel, is_dir = self._item(raw)
        if not is_dir and "." not in name:
            name += PurePosixPath(rel).suffix
        parent = str(PurePosixPath(rel).parent)
        return await self.move_pairs([(raw, name if parent == "." else f"{parent}/{name}")])

    async def move_pairs(self, raw_pairs: list[tuple[str, str]]
                         ) -> tuple[str | None, list[tuple[str, str]]]:
        """Move each (source, destination) as one commit. Returns the commit and every
        moved file (old, new) so callers can carry what is keyed by path."""
        perms = await self._ready()
        if not raw_pairs:
            raise OwnerOpError("nothing_selected")
        async with self.s.lock:
            plan: list[tuple[str, str, bool]] = []
            for src_raw, dst_raw in raw_pairs:
                src, is_dir = self._item(src_raw)
                dst = self._norm(dst_raw) if is_dir else self._note(dst_raw)
                if not is_dir and PurePosixPath(dst).suffix.lower() not in TEXT_SUFFIXES:
                    raise OwnerOpError("not_text")
                if is_dir and is_inside(dst, src):
                    raise OwnerOpError("into_itself")
                if src == dst:
                    continue
                if self._fs(dst).exists() and dst.casefold() != src.casefold():
                    raise OwnerOpError("exists")
                if any(is_inside(src, s) or is_inside(s, src) or is_inside(dst, d)
                       or is_inside(d, dst) for s, d, _ in plan):
                    raise OwnerOpError("overlap")
                self._may_leave(perms, src)
                plan.append((src, dst, is_dir))
            files: list[tuple[str, str]] = []
            for src, dst, is_dir in plan:
                found = self._files(src) if is_dir else [src]
                files += [(f, dst + f[len(src):]) for f in found]
            done: list[tuple[Path, Path]] = []

            def run() -> None:
                for src, dst, _ in plan:
                    s, d = self.s.root / src, self.s.root / dst
                    d.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(s, d)
                    done.append((s, d))

            def undo() -> None:
                for s, d in reversed(done):
                    os.replace(d, s)

            try:
                await asyncio.to_thread(run)
            except OSError as exc:
                await asyncio.to_thread(undo)
                raise OwnerOpError("git_error") from exc
            if not files:
                return None, []
            if len(plan) == 1:
                src, dst, is_dir = plan[0]
                what = f"{src}/ -> {dst}/ ({len(files)} files)" if is_dir else f"{src} -> {dst}"
            else:
                what = f"{len(plan)} items"
            sha = await self._commit([p for pair in files for p in pair],
                                     f"panel move: {what}", undo)
        if self.on_moved is not None and sha is not None:
            try:
                await self.on_moved(files)
            except Exception:  # the move stands; the owner sees the note where it is
                logging.getLogger(__name__).exception("guest mark not carried after a "
                                                      "panel move")
        return sha, files

    async def recent(self, limit: int = 30) -> list[tuple[Commit, list[str]]]:
        """Latest commits over the whole tree with the paths each touched."""
        await self._ready()
        log = [self._label(c) for c in await self.s.git.log(None, limit)]
        touched = await self.s.git.touched_paths([c.sha for c in log])
        return [(c, touched.get(c.sha, [])) for c in log]

    async def search(self, query: str, limit: int = 50) -> list[tuple[str, str]]:
        """Notes whose path or text contains ``query`` (any case): (path, snippet)."""
        await self._ready()
        q = query.strip().casefold()
        if not q:
            return []
        root = self.s.root

        def scan() -> list[tuple[str, str]]:
            hits: list[tuple[str, str]] = []
            for path, text in iter_notes(root):
                pos = text.casefold().find(q)
                if q in path.casefold() or pos >= 0:
                    flat = " ".join(text[max(0, pos - 60):pos + 140].split()) if pos >= 0 \
                        else ""
                    hits.append((path, flat))
                    if len(hits) >= limit:
                        break
            return hits

        return await asyncio.to_thread(scan)

    async def folders(self) -> list[str]:
        """Every visible folder (for the move dialog), sorted."""
        await self._ready()
        root = self.s.root

        def walk() -> list[str]:
            out = []
            for dirpath, dirnames, _ in os.walk(root, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if is_visible_name(d)
                                     and not os.path.islink(os.path.join(dirpath, d)))
                rel = Path(dirpath).relative_to(root).as_posix()
                if rel != ".":
                    out.append(rel)
                if len(out) > 2000:
                    break
            return sorted(out, key=str.casefold)

        return await asyncio.to_thread(walk)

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


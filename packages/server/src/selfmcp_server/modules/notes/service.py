"""Notes service: Markdown tree + git, permissions, search index (ARCH §8).

All mutations run under one ``asyncio.Lock`` (single writer) and each successful
mutation is exactly one git commit authored ``"<client label> via SelfMCP"``.
Permissions are checked on the caller's spelling before the filesystem is touched,
and errors echo that spelling, so hidden (``read: none``) notes look exactly like
missing ones. Paths are then mapped to their stored spelling (``PathValidator.canonical``)
so case-insensitive filesystems cannot alias a hidden folder.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from selfmcp_core.contracts import CallContext, Principal
from selfmcp_core.contracts.devices import DeviceView
from selfmcp_server.modules.notes.git import GitError, GitRepo
from selfmcp_server.modules.notes.index import IndexDoc, NoteIndex, query_words
from selfmcp_server.modules.notes.paths import PathError, PathValidator, is_visible_name
from selfmcp_server.modules.notes.permissions import Access, Permissions, PermissionsFile
from selfmcp_server.modules.notes.settings import NotesSettings

log = logging.getLogger(__name__)

WriteMode = Literal["create", "replace", "append", "patch"]
WRITE_MODES: tuple[str, ...] = ("create", "replace", "append", "patch")
TEXT_SUFFIXES = (".md", ".markdown", ".txt")
_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")
_RANGE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d*)\s*)?$")


@dataclass
class NotesError(Exception):
    code: str  # invalid_path, not_found, already_exists, permission_denied, append_only, ...
    message: str
    extra: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


def author_for(principal: Principal, device: DeviceView | None = None) -> str:
    """Git author from the credential (ARCH §8.5, F10/IMP-5): never the client label.
    ``device`` is the call's verified snapshot; without it the request token's one."""
    from selfmcp_server.devices.identity import commit_author, device_from_token

    return commit_author(principal, device if device is not None else device_from_token())


def _brief(exc: BaseException) -> str:
    """Exception summary safe for logs: type and SQLSTATE only. DB errors embed bound
    parameters (note text, query words) in ``str()``, so the message is never logged."""
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return type(exc).__name__ + (f" (SQLSTATE {code})" if code else "")


FRONT_MATTER_MAX = 8 * 1024


def front_matter(text: str) -> dict[str, Any] | None:
    """YAML front matter (``---`` block at the very top, at most 8 KB), or None."""
    if not text.startswith("---"):
        return None
    head = text[:FRONT_MATTER_MAX + 8]
    m = re.match(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", head, re.S)
    if not m:
        return None
    import yaml

    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return None
    return meta if isinstance(meta, dict) else None


def applies_fields(text: str, device: DeviceView | None,
                   device_ids: dict[str, str] | None = None) -> dict[str, Any]:
    """``applies`` / ``missing`` of a note for the calling device (ARCH §5.5, §8.5): only
    for notes whose front matter has ``applies_to`` or ``requires``; flags, never hides."""
    from selfmcp_server.devices.applies import SpecError, flag, spec_from_front_matter

    meta = front_matter(text)
    if not meta or not ({"applies_to", "requires"} & set(meta)):
        return {}
    try:
        spec = spec_from_front_matter(meta, device_ids)
    except SpecError:
        return {}
    return flag(spec, device)


def _client(ctx: CallContext) -> str:
    """Commit subject tag: the verified family only; a self-chosen one reads "unverified"
    (the family of a DCR client comes from its own name, IMP-2/IMP-6)."""
    family = ctx.principal.verified_family or "unverified"
    return f"{family}, call {ctx.call_id}"


class NotesService:
    def __init__(self, root: Path, index: NoteIndex, *,
                 settings: NotesSettings | None = None) -> None:
        self.root = root
        self.settings = settings or NotesSettings()
        self.index = index
        self.git = GitRepo(root, git_bin=self.settings.git_bin)
        self.validator = PathValidator(root)
        self.permissions = PermissionsFile(root / ".selfmcp" / "permissions.yaml")
        self.lock = asyncio.Lock()
        self._started = False
        self._start_lock = asyncio.Lock()
        self._marker: str | None = None
        self._index_dirty = True

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            await self.git.ensure()
            self.permissions.ensure_exists()
            try:
                self._marker = await self.index.marker()
                self._index_dirty = False
            except Exception as exc:
                log.error("notes index unavailable at startup: %s", _brief(exc))
            self._started = True
        try:
            await self._ensure_index()
        except Exception as exc:  # search retries; reads and writes work without the index
            log.error("notes index rebuild at startup failed: %s", _brief(exc))

    async def _ready(self) -> Permissions:
        if not self._started:
            await self.start()
        return self.permissions.get()

    async def _expected_marker(self) -> str:
        return f"{await self.git.head()}:{self.permissions.get().fingerprint}"

    async def _ensure_index(self) -> None:
        expected = await self._expected_marker()
        if self._index_dirty or self._marker != expected:
            async with self.lock:
                expected = await self._expected_marker()
                if self._index_dirty or self._marker != expected:
                    await self._rebuild_locked(expected)

    async def reindex(self) -> int:
        """Rebuild the whole index from the working tree; returns indexed note count."""
        await self._ready()
        async with self.lock:
            return await self._rebuild_locked(await self._expected_marker())

    async def _rebuild_locked(self, marker: str) -> int:
        perms = self.permissions.get()
        docs = await asyncio.to_thread(self._collect_docs, perms)
        head = await self.git.head() or ""
        try:
            await self.index.replace_all(docs, head, marker)
        except Exception as exc:
            self._index_dirty = True
            log.error("notes index rebuild failed: %s", _brief(exc))
            raise
        self._marker, self._index_dirty = marker, False
        return len(docs)

    def _collect_docs(self, perms: Permissions) -> list[IndexDoc]:
        docs: list[IndexDoc] = []
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            rel_dir = Path(dirpath).relative_to(self.root).as_posix()
            rel_dir = "" if rel_dir == "." else rel_dir
            dirnames[:] = [d for d in dirnames if is_visible_name(d)
                           and not os.path.islink(os.path.join(dirpath, d))]
            for name in filenames:
                rel = f"{rel_dir}/{name}" if rel_dir else name
                doc = self._doc_for(rel, perms)
                if doc is not None:
                    docs.append(doc)
        return docs

    def _doc_for(self, rel: str, perms: Permissions) -> IndexDoc | None:
        """IndexDoc for an indexable note, None for anything that must not be indexed."""
        name = PurePosixPath(rel).name
        if not is_visible_name(name) or not rel.lower().endswith(TEXT_SUFFIXES):
            return None
        if not perms.readable_for_someone(rel):
            return None
        full = self.root / rel
        if full.is_symlink() or not full.is_file():
            return None
        try:
            body = full.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        mtime = datetime.fromtimestamp(full.stat().st_mtime, UTC)
        return IndexDoc(rel, body, mtime)

    async def _index_changes(self, paths: list[str]) -> None:
        """Incremental update after a commit (called under the lock)."""
        perms = self.permissions.get()
        marker = await self._expected_marker()
        changes = {p: self._doc_for(p, perms) for p in paths}
        try:
            await self.index.update(changes, await self.git.head() or "", marker)
            self._marker = marker
        except Exception as exc:
            self._index_dirty = True  # rebuilt on the next search
            log.error("notes index update failed: %s", _brief(exc))

    # ------------------------------------------------------------ helpers
    def _norm(self, raw: Any, *, allow_root: bool = False) -> str:
        if raw is None and allow_root:
            return ""
        try:
            return self.validator.normalize(raw, allow_root=allow_root)
        except PathError as exc:
            raise NotesError("invalid_path", str(exc)) from exc

    def _canon(self, rel: str) -> str:
        """Stored spelling of ``rel``; call only after the permission check."""
        try:
            return self.validator.canonical(rel)
        except PathError as exc:
            raise NotesError("invalid_path", str(exc)) from exc

    def _fs(self, rel: str) -> Path:
        try:
            return self.validator.resolve(rel)
        except PathError as exc:
            raise NotesError("invalid_path", str(exc)) from exc

    @staticmethod
    def _check_principal(p: Principal, scope: str) -> None:
        if p.kind != "owner":
            raise NotesError("permission_denied", "notes are not shared with this link")
        if "mcp" not in p.scopes and scope not in p.scopes and "notes:write" not in p.scopes:
            raise NotesError("insufficient_scope", f"this connection lacks the '{scope}' scope; "
                             "the owner can widen it in panel -> Connections")

    def _readable(self, perms: Permissions, p: Principal, rel: str,
                  shown: str | None = None) -> Access:
        acc = perms.access(rel, p)
        if not acc.read:
            raise NotesError("not_found", f"note not found: {shown or rel}")
        return acc

    def _need_write(self, perms: Permissions, p: Principal, rel: str,
                    level: Literal["append", "all"]) -> Access:
        acc = perms.access(rel, p)
        if acc.write == "none" or (level == "all" and acc.write == "append"):
            where = perms.writable_prefixes(p)
            hint = ("writable here: " + ", ".join(where)) if where else "no writable folders"
            if acc.write == "append":
                raise NotesError("append_only", f"'{rel}' is in an append-only folder: only "
                                 "mode=create (new note) or mode=append are allowed",
                                 {"writable": where})
            raise NotesError("permission_denied", f"no write permission for '{rel}' ({hint})",
                             {"writable": where})
        return acc

    def _note_path(self, rel: str) -> str:
        name = PurePosixPath(rel).name
        if "." not in name:
            rel += ".md"
        elif not rel.lower().endswith(TEXT_SUFFIXES):
            raise NotesError("invalid_path", "notes must be .md, .markdown or .txt files")
        return self._norm(rel)

    @staticmethod
    def _read_text(full: Path, rel: str) -> str:
        try:
            with open(full, encoding="utf-8", newline="") as fh:
                return fh.read()
        except UnicodeDecodeError as exc:
            raise NotesError("not_text", f"'{rel}' is not a UTF-8 text note") from exc

    @staticmethod
    def _atomic_write(full: Path, data: str | bytes) -> None:
        full.parent.mkdir(parents=True, exist_ok=True)
        tmp = full.with_name(f".{full.name}.selfmcp-tmp")
        raw = data.encode("utf-8") if isinstance(data, str) else data
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, full)

    async def _commit(self, paths: list[str], ctx: CallContext, message: str,
                      undo: Callable[[], None]) -> str | None:
        """Commit ``paths``; on failure unstage them and run ``undo``, which restores the
        snapshot taken before this call (never ``git checkout``/unlink of unknown files)."""
        try:
            sha = await self.git.commit_paths(paths, author=author_for(ctx.principal, ctx.device),
                                              message=message)
        except GitError as exc:
            await self.git.unstage(paths)
            try:
                undo()
            except OSError as undo_exc:
                log.error("notes rollback failed: %s", _brief(undo_exc))
            log.error("notes commit failed: %s", exc)
            raise NotesError("git_error", "could not commit the change; nothing was saved") \
                from exc
        if sha is not None:
            await self._index_changes(paths)
        return sha

    # ------------------------------------------------------------ tools
    async def search(self, principal: Principal, query: str, *, folder: str | None = None,
                     limit: int = 8, device: DeviceView | None = None,
                     device_ids: dict[str, str] | None = None) -> dict[str, Any]:
        """Hits for ``principal``. With ``device`` (the call's snapshot) a hit whose note has
        ``applies_to``/``requires`` carries ``applies``/``missing`` and non-applying hits
        rank after the others (flag, not hide)."""
        self._check_principal(principal, "notes:read")
        perms = await self._ready()
        folder_rel = self._norm(folder or "", allow_root=True)
        limit = max(1, min(int(limit), self.settings.search_limit_max))
        if folder_rel and not perms.folder_visible(folder_rel, principal):
            return {"query": query, "hits": []}
        folder_rel = self._canon(folder_rel)
        try:
            await self._ensure_index()
            raw = await self.index.search(query, folder=folder_rel, limit=limit * 4 + 20)
        except Exception as exc:
            log.error("notes search failed: %s", _brief(exc))
            raise NotesError("search_unavailable", "note search is temporarily unavailable; "
                             "notes_list and notes_read still work") from exc
        words = query_words(query)
        hits: list[dict[str, Any]] = []
        seen: set[str] = set()
        for h in raw:
            if h.path in seen:
                continue
            acc = perms.access(h.path, principal)
            if not acc.read:
                continue
            seen.add(h.path)
            hit: dict[str, Any] = {"path": h.path, "heading": h.heading,
                                   "snippet": _snippet(h.text, words),
                                   "score": round(h.score, 4)}
            if acc.sensitive:
                hit["sensitive"] = True
            hit.update(self._applies(h.path, device, device_ids))
            hits.append(hit)
            if len(hits) >= limit * 2:  # room to rank non-applying hits lower
                break
        hits.sort(key=lambda x: x.get("applies") is False)  # stable: score order otherwise
        return {"query": query, "hits": hits[:limit]}

    def _applies(self, rel: str, device: DeviceView | None,
                 device_ids: dict[str, str] | None) -> dict[str, Any]:
        try:
            with open(self._fs(rel), encoding="utf-8") as fh:
                head = fh.read(FRONT_MATTER_MAX + 16)
        except (OSError, UnicodeDecodeError, NotesError):
            return {}
        return applies_fields(head, device, device_ids)

    async def read(self, principal: Principal, path: str, *,
                   range_: str | None = None, device: DeviceView | None = None,
                   device_ids: dict[str, str] | None = None) -> dict[str, Any]:
        self._check_principal(principal, "notes:read")
        perms = await self._ready()
        shown = self._norm(path)
        self._readable(perms, principal, shown)
        rel = self._canon(shown)
        if "." not in PurePosixPath(rel).name and not (self.root / rel).is_dir():
            self._readable(perms, principal, self._norm(shown + ".md"), shown)
            rel = self._canon(self._norm(rel + ".md"))
        acc = self._readable(perms, principal, rel, shown)
        full = self._fs(rel)
        if not full.is_file():
            raise NotesError("not_found", f"note not found: {shown}")
        content = self._read_text(full, rel)
        lines = content.splitlines(keepends=True)
        total = len(lines)
        start, end = 1, total
        if range_:
            m = _RANGE.match(str(range_))
            if not m:
                raise NotesError("invalid_argument", "range must look like '10-40' (lines)")
            start = max(1, int(m.group(1)))
            end = min(max(int(m.group(2)) if m.group(2) else total, start), total)
        selected = lines[start - 1:end]
        text_out, truncated = "", False
        budget = self.settings.max_read_chars
        for i, line in enumerate(selected):
            if len(text_out) + len(line) > budget:
                truncated = True
                if i == 0:  # one huge line: return its beginning
                    text_out, end = line[:budget], start
                else:
                    end = start + i - 1
                break
            text_out += line
        out: dict[str, Any] = {"path": rel, "content": text_out, "start_line": start,
                               "end_line": end, "total_lines": total, "truncated": truncated}
        if acc.sensitive:
            out["sensitive"] = True
        out.update(applies_fields(content, device, device_ids))
        return out

    async def write(self, ctx: CallContext, path: str, content: str, mode: str = "create", *,
                    old_text: str | None = None) -> dict[str, Any]:
        p = ctx.principal
        self._check_principal(p, "notes:write")
        if mode not in WRITE_MODES:
            raise NotesError("invalid_argument", f"mode must be one of {list(WRITE_MODES)}")
        if not isinstance(content, str):
            raise NotesError("invalid_argument", "content must be a string")
        perms = await self._ready()
        shown = self._note_path(self._norm(path))
        level: Literal["append", "all"] = "append" if mode in ("create", "append") else "all"
        self._need_write(perms, p, shown, level)
        async with self.lock:
            rel = self._canon(shown)
            full = self._fs(rel)
            if full.is_dir():
                raise NotesError("invalid_path", f"'{rel}' is a folder")
            exists = full.is_file()
            current = self._read_text(full, rel) if exists else ""
            if mode == "create":
                if exists:
                    raise NotesError("already_exists", f"'{rel}' already exists; use "
                                     "mode=replace, append or patch")
                new = content
            elif mode == "replace":
                if not exists:
                    raise NotesError("not_found", f"note not found: {rel} (use mode=create)")
                new = content
            elif mode == "append":
                sep = "" if not current or current.endswith("\n") else "\n"
                new = current + sep + content
            else:  # patch
                if not exists:
                    raise NotesError("not_found", f"note not found: {rel}")
                if not old_text:
                    raise NotesError("invalid_argument", "mode=patch needs old_text (the exact "
                                     "text to replace) and content (its replacement)")
                count = current.count(old_text)
                if count != 1:
                    raise NotesError("patch_mismatch", f"old_text found {count} times; it "
                                     "must match exactly once", {"matches": count})
                new = current.replace(old_text, content, 1)
            size = len(new.encode("utf-8"))
            if size > self.settings.max_write_bytes:
                raise NotesError("too_large", f"note would be {size} bytes; the limit is "
                                 f"{self.settings.max_write_bytes}")
            if exists and new == current:
                return {"path": rel, "mode": mode, "changed": False, "note_commit": None}
            before = full.read_bytes() if exists else None

            def undo() -> None:
                if before is None:
                    full.unlink(missing_ok=True)  # created by this call only
                else:
                    self._atomic_write(full, before)

            self._atomic_write(full, new)
            sha = await self._commit([rel], ctx, f"notes_write: {rel} ({_client(ctx)})", undo)
        return {"path": rel, "mode": mode, "changed": sha is not None, "note_commit": sha,
                "bytes": size}

    async def import_file(self, path: str, data: bytes, *, author: str,
                          message: str) -> tuple[str, bytes]:
        """Owner import (the installer's upload, ADR 0071): store ``data`` exactly (text or
        an image) at ``path``, replacing an earlier copy, as one commit. Not a tool: the
        caller has checked the owner session. Returns the stored path and the bytes as
        they are now on disk (re-read, so the caller hashes what was really stored)."""
        await self._ready()
        rel0 = self._norm(path)
        if len(data) > self.settings.import_max_bytes:
            raise NotesError("too_large", f"'{rel0}' is {len(data)} bytes; the limit is "
                             f"{self.settings.import_max_bytes}")
        async with self.lock:
            rel = self._canon(rel0)
            full = self._fs(rel)
            if full.is_dir():
                raise NotesError("invalid_path", f"'{rel}' is a folder")
            before = full.read_bytes() if full.is_file() else None
            if before != data:
                def undo() -> None:
                    if before is None:
                        full.unlink(missing_ok=True)  # created by this call only
                    else:
                        self._atomic_write(full, before)

                self._atomic_write(full, data)
                try:
                    sha = await self.git.commit_paths([rel], author=author, message=message)
                except GitError as exc:
                    await self.git.unstage([rel])
                    undo()
                    raise NotesError("git_error", "could not commit the import; nothing "
                                     "was saved") from exc
                if sha is not None:
                    await self._index_changes([rel])
            return rel, full.read_bytes()

    async def read_stored(self, path: str) -> bytes | None:
        """The bytes stored at ``path`` (owner import check), or None."""
        await self._ready()
        try:
            full = self._fs(self._canon(self._norm(path)))
        except NotesError:
            return None
        return full.read_bytes() if full.is_file() else None

    async def list(self, principal: Principal, folder: str | None = None, *,
                   recursive: bool = False, max_entries: int = 500) -> dict[str, Any]:
        self._check_principal(principal, "notes:read")
        perms = await self._ready()
        shown = self._norm(folder or "", allow_root=True)
        if shown and not perms.folder_visible(shown, principal):
            raise NotesError("not_found", f"folder not found: {shown}")
        rel = self._canon(shown)
        base = self._fs(rel)
        if not base.is_dir():
            raise NotesError("not_found", f"folder not found: {shown}")
        entries: list[dict[str, Any]] = []
        truncated = False
        stack = [rel]
        while stack:
            cur = stack.pop(0)
            try:
                names = sorted(os.listdir(self.root / cur if cur else self.root),
                               key=str.casefold)
            except OSError:
                continue
            for name in names:
                if not is_visible_name(name):
                    continue
                child = f"{cur}/{name}" if cur else name
                full = self.root / child
                if full.is_symlink():
                    continue
                if full.is_dir():
                    if not perms.folder_visible(child, principal):
                        continue
                    entries.append({"path": child + "/", "type": "folder"})
                    if recursive:
                        stack.append(child)
                elif full.is_file() and perms.access(child, principal).read:
                    entries.append({"path": child, "type": "note",
                                    "size": full.stat().st_size})
                if len(entries) >= max_entries:
                    truncated = True
                    stack.clear()
                    break
        return {"folder": rel + "/" if rel else "/", "entries": entries, "truncated": truncated}

    async def move(self, ctx: CallContext, src: str, dst: str) -> dict[str, Any]:
        p = ctx.principal
        self._check_principal(p, "notes:write")
        perms = await self._ready()
        src_shown = self._norm(src)
        dst_shown = self._note_path(self._norm(dst))
        self._readable(perms, p, src_shown)
        self._need_write(perms, p, src_shown, "all")
        self._need_write(perms, p, dst_shown, "all")
        async with self.lock:
            src_rel, dst_rel = self._canon(src_shown), self._canon(dst_shown)
            s, d = self._fs(src_rel), self._fs(dst_rel)
            if not s.is_file():
                raise NotesError("not_found", f"note not found: {src_rel}")
            if d.exists():
                raise NotesError("already_exists", f"'{dst_rel}' already exists")
            if src_rel == dst_rel:
                raise NotesError("invalid_argument", "source and destination are the same")
            d.parent.mkdir(parents=True, exist_ok=True)
            os.replace(s, d)
            sha = await self._commit([src_rel, dst_rel], ctx,
                                     f"notes_move: {src_rel} -> {dst_rel} ({_client(ctx)})",
                                     lambda: os.replace(d, s))
        return {"from": src_rel, "to": dst_rel, "note_commit": sha}

    async def delete(self, ctx: CallContext, path: str) -> dict[str, Any]:
        """Delete one note as one git commit, so ``notes_history`` shows it and
        ``notes_revert`` brings it back (ADR 0095). Needs full write permission on the
        path, like ``notes_move`` (an append-only folder never loses notes)."""
        p = ctx.principal
        self._check_principal(p, "notes:write")
        perms = await self._ready()
        shown = self._norm(path)
        if not (self.root / self._canon(shown)).exists() \
                and "." not in PurePosixPath(shown).name:
            shown = self._norm(shown + ".md")
        self._readable(perms, p, shown)
        try:
            self._need_write(perms, p, shown, "all")
        except NotesError as exc:
            if exc.code != "append_only":
                raise
            raise NotesError("append_only", f"'{shown}' is in an append-only folder: notes "
                             "there cannot be deleted", exc.extra) from None
        async with self.lock:
            rel = self._canon(shown)
            full = self._fs(rel)
            if not full.is_file():
                raise NotesError("not_found", f"note not found: {rel}")
            before = full.read_bytes()
            full.unlink()

            def undo() -> None:
                full.parent.mkdir(parents=True, exist_ok=True)
                full.write_bytes(before)

            sha = await self._commit([rel], ctx, f"notes_delete: {rel} ({_client(ctx)})",
                                     undo)
        return {"path": rel, "note_commit": sha, "deleted": sha is not None}

    async def history(self, principal: Principal, path: str, *,
                      limit: int = 20) -> dict[str, Any]:
        self._check_principal(principal, "notes:read")
        perms = await self._ready()
        shown = self._norm(path)
        hidden = NotesError("not_found", f"note not found: {shown}")
        if not perms.folder_visible(shown, principal):
            raise hidden
        rel = self._canon(shown)
        if not (self.root / rel).exists() and "." not in PurePosixPath(rel).name:
            if not perms.access(self._norm(shown + ".md"), principal).read:
                raise hidden
            rel = self._canon(self._norm(rel + ".md"))
        full = self.root / rel
        is_dir = full.is_dir()
        if not is_dir and not perms.access(rel, principal).read:
            raise hidden
        limit = max(1, min(int(limit), 100))
        # Fetch extra: commits that only touched hidden notes are dropped below.
        commits = await self.git.log(rel, min(limit * 4, 400), follow=not is_dir)
        touched = await self.git.touched_paths([c.sha for c in commits])
        out: list[dict[str, Any]] = []
        for c in commits:
            readable = [perms.access(t, principal).read for t in touched.get(c.sha, [])]
            if not any(readable):
                continue  # touched only notes this caller cannot see
            out.append({"sha": c.sha, "at": c.at.isoformat(), "author": c.author,
                        "message": c.message if all(readable) else "(hidden)"})
            if len(out) >= limit:
                break
        if not out:
            raise NotesError("not_found", f"no history for {shown}")
        return {"path": rel, "commits": out}

    async def revert(self, ctx: CallContext, sha: str) -> dict[str, Any]:
        p = ctx.principal
        self._check_principal(p, "notes:write")
        perms = await self._ready()
        if not isinstance(sha, str) or not _SHA.match(sha):
            raise NotesError("invalid_argument", "sha must be a commit id (7-40 hex chars)")
        async with self.lock:
            full_sha = await self.git.resolve_commit(sha.lower())
            if full_sha is None:
                raise NotesError("not_found", f"commit not found: {sha}")
            parents = await self.git.parents(full_sha)
            if len(parents) != 1:
                raise NotesError("invalid_argument", "only single-parent note commits can be "
                                 "reverted (not the initial commit or merges)")
            paths = await self.git.changed_paths(full_sha)
            for rel in paths:
                try:
                    self.validator.normalize(rel)
                except PathError as exc:
                    raise NotesError("permission_denied", "this commit touches files that "
                                     "cannot be changed by tools") from exc
                acc = perms.access(rel, p)
                if acc.write != "all":
                    raise NotesError("permission_denied", "this commit touches notes you may "
                                     "not change (revert needs full write permission)")
            try:
                new = await self.git.revert(
                    full_sha, author=author_for(p, ctx.device),
                    message=f"notes_revert: {full_sha[:12]} ({_client(ctx)})")
            except GitError as exc:
                raise NotesError("conflict", "later edits conflict with this revert; read the "
                                 "note and write the wanted content instead") from exc
            if new is not None:
                await self._index_changes(paths)
        return {"reverted": full_sha, "paths": paths, "note_commit": new,
                "changed": new is not None}


def _snippet(text: str, words: list[str], width: int = 240) -> str:
    flat = " ".join(text.split())
    low = flat.casefold()
    pos = min((i for i in (low.find(w) for w in words) if i >= 0), default=0)
    start = max(0, pos - width // 3)
    piece = flat[start:start + width]
    return ("…" if start > 0 else "") + piece + ("…" if start + width < len(flat) else "")

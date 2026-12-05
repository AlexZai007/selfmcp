"""Space-scoped notes for guests (ARCH §15A.3; ADR 0088 #6, #11; critique G6, G8, G10, G18).

The owner's ``NotesService`` refuses every non-owner principal, so the guest surface works
on the same repository through this adapter:

- every path is canonical (``canonical_note_path``) and must pass ``SpaceScope
  .note_allowed`` both as asked and in its stored spelling (whole-component prefixes);
- the owner's ``permissions.yaml`` only narrows: an explicit ``read: none``/``write: none``
  rule, a ``who`` list without this guest, ``append`` and ``sensitive: true`` all apply;
  the file's *default* (``write: none``) does not, since sharing a folder for writing is
  the owner's grant;
- search runs per granted prefix with the prefix in the index query (before rank and
  limit), never over the whole repository;
- history shows commits that touched only paths in scope, authors reduced to ``owner`` or
  ``guest:<id>`` (owner device names never reach a guest);
- writes commit as ``guest:<uuid> via SelfMCP`` (from the credential) and mark the path in
  ``note_provenance`` (the owner's AI then reads it wrapped as guest content).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal

from selfmcp_core.contracts import CallContext, Principal
from selfmcp_core.contracts.spaces import (
    SpaceScope,
    canonical_note_path,
    ignored_front_matter_key,
    under_prefix,
)
from selfmcp_server.modules.notes.index import query_words
from selfmcp_server.modules.notes.paths import is_visible_name
from selfmcp_server.modules.notes.permissions import Permissions
from selfmcp_server.modules.notes.service import (
    TEXT_SUFFIXES,
    WRITE_MODES,
    NotesError,
    NotesService,
    front_matter,
)

_RANGE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d*)\s*)?$")
HISTORY_MAX = 50
LIST_MAX = 500

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class GuestAccess:
    read: bool
    write: Literal["none", "append", "all"]


def guest_access(perms: Permissions, path: str, principal: Principal) -> GuestAccess:
    """Owner rules narrowing a guest (see module doc). Rules are longest-prefix first."""
    read_spec: Any = None
    write_spec: Any = None
    sensitive = False
    for r in perms.rules:  # sorted longest prefix first by the loader
        if not r.matches(path):
            continue
        if read_spec is None and r.read is not None:
            read_spec = r.read
        if write_spec is None and r.write is not None:
            write_spec = r.write
        if r.sensitive:
            sensitive = True
    if perms.default.read == "none" and read_spec is None:
        read_spec = "none"
    if sensitive or perms.default.sensitive:
        return GuestAccess(False, "none")
    who = {principal.principal_id}
    read = not (read_spec == "none" or (isinstance(read_spec, tuple)
                                        and not who & set(read_spec)))
    write: Literal["none", "append", "all"] = "all"
    if write_spec == "none" or (isinstance(write_spec, tuple) and not who & set(write_spec)):
        write = "none"
    elif write_spec == "append":
        write = "append"
    if not read:
        write = "none"
    return GuestAccess(read, write)


def _guest_author(author: str) -> str:
    """Git author name -> what a guest may see."""
    head = author.split(" ", 1)[0]
    return head if head.startswith("guest:") else "owner"


class GuestNotes:
    def __init__(self, service: NotesService) -> None:
        self.svc = service

    # ---- gates
    def _path(self, raw: Any, scope: SpaceScope, op: Literal["read", "write"]) -> str:
        """Canonical, in scope, valid for the repository; ``not_found`` otherwise (the
        same answer for "outside the space" and "does not exist")."""
        try:
            p = canonical_note_path(str(raw or "").strip())
        except ValueError:
            raise NotesError("invalid_path", "invalid note path") from None
        if p.endswith("/") or not scope.note_allowed(p, op):
            raise NotesError("not_found", f"note not found in this space: {p[:200]}")
        return self.svc._norm(p)

    def _stored(self, rel: str, scope: SpaceScope, op: Literal["read", "write"]) -> str:
        """The stored spelling must still be in scope (case-insensitive filesystems)."""
        canon = self.svc._canon(rel)
        if not scope.note_allowed(canon, op):
            raise NotesError("not_found", f"note not found in this space: {rel[:200]}")
        return canon

    async def _perms(self) -> Permissions:
        return await self.svc._ready()

    # ---- tools
    async def read(self, scope: SpaceScope, principal: Principal, path: str,
                   range_: str | None = None) -> dict[str, Any]:
        perms = await self._perms()
        rel = self._path(path, scope, "read")
        if "." not in PurePosixPath(rel).name:
            rel = self._path(rel + ".md", scope, "read")
        rel = self._stored(rel, scope, "read")
        if not guest_access(perms, rel, principal).read:
            raise NotesError("not_found", f"note not found in this space: {rel}")
        full = self.svc._fs(rel)
        if not full.is_file():
            raise NotesError("not_found", f"note not found in this space: {rel}")
        content = self.svc._read_text(full, rel)
        lines = content.splitlines(keepends=True)
        total = len(lines)
        start, end = 1, total
        if range_:
            m = _RANGE.match(str(range_))
            if not m:
                raise NotesError("invalid_argument", "range must look like '10-40' (lines)")
            start = max(1, int(m.group(1)))
            end = min(max(int(m.group(2)) if m.group(2) else total, start), total)
        text = "".join(lines[start - 1:end])
        budget = self.svc.settings.max_read_chars
        truncated = len(text) > budget
        return {"path": rel, "content": text[:budget], "start_line": start, "end_line": end,
                "total_lines": total, "truncated": truncated}

    async def search(self, scope: SpaceScope, principal: Principal, query: str,
                     limit: int = 8) -> dict[str, Any]:
        prefixes = scope.search_prefixes()
        if not prefixes:
            return {"query": query, "hits": []}
        perms = await self._perms()
        limit = max(1, min(int(limit), 20))
        await self.svc._ensure_index()
        words = query_words(query)
        hits: dict[str, dict[str, Any]] = {}
        for pre in prefixes:
            if not pre.endswith("/"):
                # a single shared note: matched in its own text, never through a query over
                # its parent folder (no out-of-scope chunk is loaded, G10)
                hit = self._match_one(pre, words, perms, principal)
                if hit is not None and hit["path"] not in hits:
                    hits[hit["path"]] = hit
                continue
            raw = await self.svc.index.search(query, folder=pre.rstrip("/"),
                                              limit=limit * 4 + 20)
            for h in raw:
                if h.path in hits or not any(under_prefix(h.path, p) for p in prefixes):
                    continue
                if not guest_access(perms, h.path, principal).read:
                    continue
                hits[h.path] = {"path": h.path, "heading": h.heading,
                                "snippet": _snippet(h.text, words),
                                "score": round(h.score, 4)}
        ranked = sorted(hits.values(), key=lambda x: -float(x["score"]))[:limit]
        return {"query": query, "hits": ranked}

    def _match_one(self, rel: str, words: list[str], perms: Permissions,
                   principal: Principal) -> dict[str, Any] | None:
        if not words or not guest_access(perms, rel, principal).read:
            return None
        try:
            full = self.svc._fs(rel)
            if full.is_symlink() or not full.is_file():
                return None
            text = self.svc._read_text(full, rel)
        except (NotesError, OSError, ValueError):
            return None
        low = text.lower()
        found = [w for w in words if w.lower() in low]
        if not found:
            return None
        return {"path": rel, "heading": None, "snippet": _snippet(text, found),
                "score": round(len(found) / len(words), 4)}

    async def list(self, scope: SpaceScope, principal: Principal,
                   folder: str | None = None) -> dict[str, Any]:
        perms = await self._perms()
        prefixes = scope.search_prefixes() or ()
        if not folder:
            return {"folder": "/", "entries": [
                {"path": p, "type": "folder" if p.endswith("/") else "note"}
                for p in prefixes]}
        try:
            f = canonical_note_path(str(folder).rstrip("/") + "/")
        except ValueError:
            raise NotesError("invalid_path", "invalid folder") from None
        if not any(f.startswith(p) for p in prefixes if p.endswith("/")):
            raise NotesError("not_found", f"folder not found in this space: {f}")
        base = self.svc._fs(self.svc._norm(f.rstrip("/")))
        if not base.is_dir():
            raise NotesError("not_found", f"folder not found in this space: {f}")
        entries: list[dict[str, Any]] = []
        stack = [f.rstrip("/")]
        truncated = False
        while stack and not truncated:
            cur = stack.pop(0)
            try:
                names = sorted(os.listdir(self.svc.root / cur), key=str.casefold)
            except OSError:
                continue
            for name in names:
                if not is_visible_name(name):
                    continue
                child = f"{cur}/{name}"
                full = self.svc.root / child
                if full.is_symlink():
                    continue
                if full.is_dir():
                    if guest_access(perms, child, principal).read:
                        entries.append({"path": child + "/", "type": "folder"})
                        stack.append(child)
                elif (full.is_file() and scope.note_allowed(child, "read")
                      and guest_access(perms, child, principal).read):
                    entries.append({"path": child, "type": "note",
                                    "size": full.stat().st_size})
                if len(entries) >= LIST_MAX:
                    truncated = True
                    break
        return {"folder": f, "entries": entries, "truncated": truncated}

    async def history(self, scope: SpaceScope, principal: Principal, path: str,
                      limit: int = 20) -> dict[str, Any]:
        perms = await self._perms()
        rel = self._path(path, scope, "read")
        if "." not in PurePosixPath(rel).name and not (self.svc.root / rel).exists():
            rel = self._path(rel + ".md", scope, "read")
        rel = self._stored(rel, scope, "read")
        if not guest_access(perms, rel, principal).read:
            raise NotesError("not_found", f"note not found in this space: {rel}")
        limit = max(1, min(int(limit), HISTORY_MAX))
        commits = await self.svc.git.log(rel, min(limit * 4, 200), follow=False)
        touched = await self.svc.git.touched_paths([c.sha for c in commits])
        out: list[dict[str, Any]] = []
        for c in commits:
            paths = touched.get(c.sha, [])
            inside = [scope.note_allowed(t, "read") and guest_access(perms, t, principal).read
                      for t in paths]
            if not inside or not all(inside):
                continue  # a commit that also touched paths outside the space is not shown
            out.append({"sha": c.sha, "at": c.at.isoformat(), "author": _guest_author(c.author)})
            if len(out) >= limit:
                break
        if not out:
            raise NotesError("not_found", f"no history in this space for {rel}")
        return {"path": rel, "commits": out}

    async def write(self, scope: SpaceScope, ctx: CallContext, path: str, content: str,
                    mode: str = "create", old_text: str | None = None, *,
                    mark: Callable[[str, str], Awaitable[None]] | None = None,
                    ) -> dict[str, Any]:
        """``mark(path, commit)`` records guest provenance (G18). It runs under the notes
        lock before the file is touched (commit ``pending``) and again with the commit id;
        if the first call fails nothing is written, if the second fails the change is
        kept (the path is already marked) and the error is logged."""
        principal = ctx.principal
        if not principal.is_guest:
            raise NotesError("permission_denied", "guest surface only")
        if mode not in WRITE_MODES:
            raise NotesError("invalid_argument", f"mode must be one of {list(WRITE_MODES)}")
        if not isinstance(content, str):
            raise NotesError("invalid_argument", "content must be a string")
        perms = await self._perms()
        rel = self._path(path, scope, "write")
        name = PurePosixPath(rel).name
        if "." not in name:
            rel = self._path(rel + ".md", scope, "write")
        elif not rel.lower().endswith(TEXT_SUFFIXES):
            raise NotesError("invalid_path", "notes must be .md, .markdown or .txt files")
        acc = guest_access(perms, rel, principal)
        if not acc.read:
            # the same answer as a path outside the space: owner rules stay invisible
            raise NotesError("not_found", f"note not found in this space: {rel[:200]}")
        if acc.write == "none" or (acc.write == "append" and mode not in ("create", "append")):
            raise NotesError("permission_denied", f"no write permission for '{rel}' in this "
                             "space")
        svc = self.svc
        async with svc.lock:
            rel = self._stored(rel, scope, "write")
            full = svc._fs(rel)
            if full.is_dir():
                raise NotesError("invalid_path", f"'{rel}' is a folder")
            exists = full.is_file()
            current = svc._read_text(full, rel) if exists else ""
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
            else:
                if not exists:
                    raise NotesError("not_found", f"note not found: {rel}")
                if not old_text or current.count(old_text) != 1:
                    raise NotesError("patch_mismatch", "old_text must match exactly once")
                new = current.replace(old_text, content, 1)
            meta = front_matter(new) or {}
            bad = sorted(str(k) for k in meta if ignored_front_matter_key(str(k)))
            if bad and meta != (front_matter(current) or {}):
                # G8: guest text never steers the owner's devices or skills
                raise NotesError("invalid_argument", "guests cannot set these note "
                                 "properties: " + ", ".join(bad))
            size = len(new.encode("utf-8"))
            if size > svc.settings.max_write_bytes:
                raise NotesError("too_large", f"note would be {size} bytes; the limit is "
                                 f"{svc.settings.max_write_bytes}")
            if exists and new == current:
                return {"path": rel, "mode": mode, "changed": False, "note_commit": None}
            before = full.read_bytes() if exists else None

            def undo() -> None:
                if before is None:
                    full.unlink(missing_ok=True)  # created by this call only
                else:
                    svc._atomic_write(full, before)

            if mark is not None:
                await mark(rel, "pending")  # raises: nothing was written
            svc._atomic_write(full, new)
            sha = await svc._commit([rel], ctx, f"notes_write (guest): {rel} "
                                    f"(call {ctx.call_id})", undo)
            if mark is not None and sha is not None:
                try:
                    await mark(rel, sha)
                except Exception:
                    log.warning("guest provenance commit id not stored", exc_info=True)
        return {"path": rel, "mode": mode, "changed": sha is not None, "note_commit": sha,
                "bytes": size}

    async def delete(self, scope: SpaceScope, ctx: CallContext, path: str) -> dict[str, Any]:
        """Delete one note as one commit (ADR 0095). Needs a full write grant on the path
        and no narrower owner rule (append-only never loses notes); the owner restores it
        with ``notes_revert`` (guests have no revert)."""
        principal = ctx.principal
        if not principal.is_guest:
            raise NotesError("permission_denied", "guest surface only")
        perms = await self._perms()
        rel = self._path(path, scope, "write")
        name = PurePosixPath(rel).name
        if "." not in name:
            rel = self._path(rel + ".md", scope, "write")
        acc = guest_access(perms, rel, principal)
        if not acc.read:
            raise NotesError("not_found", f"note not found in this space: {rel[:200]}")
        if acc.write != "all":
            raise NotesError("permission_denied", f"no delete permission for '{rel}' in "
                             "this space")
        svc = self.svc
        async with svc.lock:
            rel = self._stored(rel, scope, "write")
            full = svc._fs(rel)
            if not full.is_file():
                raise NotesError("not_found", f"note not found in this space: {rel[:200]}")
            before = full.read_bytes()
            full.unlink()

            def undo() -> None:
                full.parent.mkdir(parents=True, exist_ok=True)
                svc._atomic_write(full, before)

            sha = await svc._commit([rel], ctx, f"notes_delete (guest): {rel} "
                                    f"(call {ctx.call_id})", undo)
        return {"path": rel, "note_commit": sha, "deleted": sha is not None}


def _snippet(text: str, words: list[str], width: int = 240) -> str:
    low = text.lower()
    pos = min((i for w in words if (i := low.find(w.lower())) >= 0), default=0)
    start = max(0, pos - width // 3)
    return text[start:start + width].replace("\n", " ").strip()

"""Note provenance (G6, G18): the store and ``NotesGuard``, a wrapper around the builtin
notes provider for the owner's side.

Guests never reach the notes module (it refuses guest principals); their notes calls go
through ``guest_front.notes.GuestNotes``, which holds the scope, the front-matter rule (G8)
and marks provenance before a guest write lands. ``NotesGuard`` handles the owner:
- results that show text or names a guest wrote (``notes_read``, search hits, list entries
  and folders, history lines) are wrapped with ``wrap_untrusted`` and the reading
  connection is tainted (``untrusted_content``);
- ``notes_move`` carries the guest mark to the new path (no laundering by a move);
- while the connection is tainted, a write or move into a folder that an active link
  shares is refused: guests would read it, so it leaves the server like a send (ADR 0091).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import PurePosixPath
from typing import Any, Literal

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import CallContext, ToolDef, ToolResult
from selfmcp_core.contracts.spaces import (
    GUEST_CONTENT_NOTICE,
    Provenance,
    ProvenanceMap,
    SpaceService,
    canonical_note_path,
    wrap_untrusted,
)
from selfmcp_core.contracts.tools import ToolsChangedCallback
from selfmcp_server.modules.spaces.repo import SpaceRepo

log = logging.getLogger(__name__)


class RepoProvenanceStore:
    """``contracts.spaces.ProvenanceStore`` over a ``SpaceRepo``."""

    def __init__(self, repo: SpaceRepo, clock: Clock = system_clock) -> None:
        self.repo = repo
        self.clock = clock

    async def mark(self, path: str, space_id: uuid.UUID, principal_id: str,
                   commit: str) -> None:
        if not principal_id.startswith("guest:"):
            raise ValueError("only guest writes are marked")
        await self.repo.mark(path, space_id, principal_id, commit, self.clock.now())

    async def lookup(self, paths: Sequence[str]) -> ProvenanceMap:
        return await self.repo.lookup(list(paths))

    async def clear(self, path: str, *, actor: str) -> bool:
        """Owner act in the panel only; an owner AI edit never calls this (G18)."""
        if actor != "owner":
            raise PermissionError("only the owner clears provenance")
        return await self.repo.clear(path, actor, self.clock.now())

    async def carry(self, src: str, dst: str) -> bool:
        """A move keeps the guest mark (G18); False when ``src`` has none."""
        return await self.repo.carry(src, dst, self.clock.now())

    async def lookup_under(self, folders: Sequence[str]) -> ProvenanceMap:
        return await self.repo.lookup_under(list(folders))


# ------------------------------------------------------------------ NotesGuard

TaintMark = Callable[[uuid.UUID], Awaitable[None]]
TaintCheck = Callable[[uuid.UUID], Awaitable[bool]]
SharedCheck = Callable[[str], Awaitable[bool]]


def _err(code: str, message: str) -> ToolResult:
    return ToolResult.text(f"Error ({code}): {message}",
                           structured={"error": code, "message": message}, is_error=True)


def _note_target(path: str) -> str:
    """Mirror of the notes module's naming: no extension means ``.md``."""
    return path if "." in PurePosixPath(path).name else path + ".md"


def quote_block(text: str) -> str:
    return "\n".join("> " + line for line in (text.splitlines() or [""]))


class NotesGuard:
    """Wraps the builtin notes ``ToolProvider`` (same id, namespace and tools).

    ``tainted(connection_id)`` says whether the connection is tainted now (the gateway's
    ``TaintTracker``); ``guest_readable(path)`` whether an active link shares ``path``.
    Without them a write into a shared folder is never held (tests, no spaces)."""

    def __init__(self, inner: Any, spaces: SpaceService, provenance: RepoProvenanceStore,
                 *, taint: TaintMark | None = None, tainted: TaintCheck | None = None,
                 guest_readable: SharedCheck | None = None) -> None:
        self.inner = inner
        self.spaces = spaces
        self.provenance = provenance
        self.taint = taint
        self.tainted = tainted
        self.guest_readable = guest_readable

    @property
    def id(self) -> str:
        return str(self.inner.id)

    @property
    def namespace(self) -> str:
        return str(self.inner.namespace)

    @property
    def kind(self) -> Literal["builtin"]:
        return "builtin"

    @property
    def service(self) -> Any:
        """The wrapped provider's ``NotesService`` (owner-side consumers: setup API, notes
        viewer and git remote)."""
        return self.inner.service

    async def list_tools(self) -> list[ToolDef]:
        return list(await self.inner.list_tools())

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self.inner.on_tools_changed(cb)

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        if ctx.principal.is_guest:
            # Guest notes go through guest_front (GuestNotes); never through the owner tools.
            return _err("unavailable", f"{name} is not available in this space")
        try:
            held = await self._held(name, args, ctx)
        except Exception:
            log.exception("shared-folder check failed")
            return _err("provenance_unavailable", "could not check who can read this "
                        "folder; try again")
        if held is not None:
            return held
        if name == "notes_move" and isinstance(args, dict):
            return await self._move(args, ctx)
        res: ToolResult = await self.inner.call(name, args, ctx)
        if res.is_error or res.structured is None:
            return res
        try:
            return await self._owner_view(name, res, ctx)
        except Exception:
            # Fail closed: never hand guest text to the owner's AI unwrapped.
            log.exception("provenance lookup failed")
            return _err("provenance_unavailable", "could not check who wrote this; try again")

    # ---- owner writes into shared folders while tainted (ADR 0091)
    async def _held(self, name: str, args: Any, ctx: CallContext) -> ToolResult | None:
        if name not in ("notes_write", "notes_move") or not isinstance(args, dict):
            return None
        if self.tainted is None or self.guest_readable is None:
            return None
        target = args.get("path") if name == "notes_write" else args.get("to")
        if not isinstance(target, str) or not await self.tainted(ctx.principal.connection_id):
            return None
        if not await self.guest_readable(_note_target(target)):
            return None
        return _err("held_tainted", "This connection just read sensitive or guest content, "
                    "and guests of a share link can read this folder. The write was not "
                    "made. Write it from a fresh connection, the notes viewer or the panel.")

    # ---- move keeps provenance (G18)
    async def _move(self, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        src, dst = _canon_or_none(args.get("from")), _canon_or_none(args.get("to"))
        pre_marked = None
        if src is not None and dst is not None:
            # Marked before the move: if this fails, nothing moved.
            try:
                if await self.provenance.carry(src, _note_target(dst)):
                    pre_marked = _note_target(dst)
            except Exception:
                log.exception("provenance carry failed")
                return _err("provenance_unavailable", "could not keep the guest mark of "
                            "this note; nothing was moved")
        res: ToolResult = await self.inner.call("notes_move", args, ctx)
        d = res.structured or {}
        real_src, real_dst = d.get("from"), d.get("to")
        if res.is_error or not isinstance(real_src, str) or not isinstance(real_dst, str):
            return res
        if real_dst == pre_marked:
            return res
        pairs = [(a, b) for a, b in d.get("moved") or () if isinstance(a, str)
                 and isinstance(b, str)] if d.get("folder") else [(real_src, real_dst)]
        try:  # a folder (ADR 0097), or the stored spelling differed from the request
            for a, b in pairs:
                await self.provenance.carry(a, b)
        except Exception:
            log.exception("provenance carry failed after a move; moving back")
            back = await self.inner.call("notes_move", {"from": real_dst, "to": real_src,
                                                        "recursive": bool(d.get("folder"))},
                                         ctx)
            note = "it was moved back" if not back.is_error else \
                f"moving it back failed too: {real_dst} may hold guest text"
            return _err("provenance_unavailable", f"could not keep the guest mark of this "
                        f"note; {note}")
        return res

    # ---- owner side
    async def _owner_view(self, name: str, res: ToolResult, ctx: CallContext) -> ToolResult:
        d = dict(res.structured or {})
        if name == "notes_read":
            prov = (await self.provenance.lookup([d.get("path", "")])).get(d.get("path", ""))
            if prov is None:
                return res
            wrapped = wrap_untrusted(d.pop("content", ""), provenance=prov)
            d.update(content=None, **wrapped)
            await self._taint(ctx)
            text = (f"Note written by {wrapped['author']} ({wrapped['provenance']}); its "
                    f"path is guest-chosen too. {GUEST_CONTENT_NOTICE}\n\n"
                    f"{quote_block(str(d.get('path', '')))}\n>\n{quote_block(wrapped['quoted'])}")
            return ToolResult.text(text, structured=d)
        if name == "notes_search":
            hits = list(d.get("hits") or [])
            pm = await self.provenance.lookup([h.get("path", "") for h in hits])
            if not pm:
                return res
            out, lines = [], []
            for h in hits:
                prov = pm.get(h.get("path", ""))
                if prov is None:
                    out.append(h)
                    lines.append(f"- {h['path']}: {h.get('snippet', '')}")
                    continue
                quoted = f"{h['path']}\n{h.get('heading') or ''}\n{h.get('snippet', '')}"
                w = wrap_untrusted(quoted.strip(), provenance=prov)
                out.append({"path": h["path"], "score": h.get("score"), **w})
                lines.append(f"- [guest content, {w['provenance']}]:\n"
                             f"{quote_block(w['quoted'])}")
            d["hits"] = out
            await self._taint(ctx)
            return ToolResult.text("\n".join(lines) + f"\n\n{GUEST_CONTENT_NOTICE}",
                                   structured=d)
        if name == "notes_list":
            entries = list(d.get("entries") or [])
            files = [e.get("path", "") for e in entries if e.get("type") != "folder"]
            folders = [e.get("path", "") for e in entries if e.get("type") == "folder"]
            pm = dict(await self.provenance.lookup(files))
            if folders:
                pm.update(await self.provenance.lookup_under(folders))
            if not pm:
                return res
            lines = []
            for e in entries:
                prov = pm.get(e.get("path", ""))
                if prov is None:
                    lines.append(str(e.get("path", "")))
                    continue
                e.update(provenance=prov.tag(), untrusted=True)
                what = "folder with guest content" if e.get("type") == "folder" \
                    else "guest content"
                lines.append(f"[{what}, {e['provenance']}]:\n{quote_block(str(e['path']))}")
            d["entries"] = entries
            await self._taint(ctx)
            return ToolResult.text("\n".join(lines) + f"\n\n{GUEST_CONTENT_NOTICE}",
                                   structured=d)
        if name == "notes_history":
            commits = list(d.get("commits") or [])
            guest = False
            for c in commits:
                author = str(c.get("author") or "")
                if author.startswith("guest:"):
                    pid = author.split(" ", 1)[0]
                    c.update(wrap_untrusted(str(c.get("message") or ""),
                                            provenance=Provenance("guest", pid)))
                    c.pop("message", None)
                    guest = True
            if not guest:
                return res
            d["commits"] = commits
            await self._taint(ctx)
            return ToolResult.text(_render_history(d), structured=d)
        return res

    async def _taint(self, ctx: CallContext) -> None:
        if self.taint is not None:
            await self.taint(ctx.principal.connection_id)


def _canon_or_none(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        return canonical_note_path(raw.strip())
    except ValueError:
        return None


def _render_history(d: dict[str, Any]) -> str:
    lines = [f"History of {d.get('path')}:"]
    for c in d.get("commits") or []:
        head = f"- {str(c.get('sha', ''))[:12]} {c.get('at', '')} {c.get('author', '')}"
        if c.get("untrusted"):
            lines.append(f"{head} [guest content]:\n{quote_block(str(c.get('quoted', '')))}")
        else:
            lines.append(f"{head}: {c.get('message', '')}")
    if any(c.get("untrusted") for c in d.get("commits") or []):
        lines.append(GUEST_CONTENT_NOTICE)
    return "\n".join(lines)

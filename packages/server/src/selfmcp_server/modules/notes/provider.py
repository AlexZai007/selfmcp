"""``NotesProvider``: the builtin ``ToolProvider`` exposing ``notes_*`` tools (ARCH §8.3).

Results carry ``structured`` data; write tools put the commit SHA in
``structured["note_commit"]`` for the dispatcher to copy into ``CallOutcome.note_commit``.
Errors are ``isError`` results with ``structured["error"]`` = a stable code.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from selfmcp_core.contracts import CallContext, ToolDef, ToolResult
from selfmcp_core.contracts.tools import ToolsChangedCallback
from selfmcp_server.modules.notes.service import WRITE_MODES, NotesError, NotesService

NAMESPACE = "notes"
PROVIDER_ID = "builtin_notes"

_PATH = {"type": "string", "description": "Note path relative to the notes root, e.g. "
         "'AI/ideas.md' ('.md' is added when there is no extension)."}

_RECURSIVE = {"type": "boolean", "default": False,
              "description": "Required true when the path is a folder: the change then "
                             "covers every note inside it. Refused when any of them may "
                             "not be changed (append-only or read-only folders)."}


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


TOOLS: list[ToolDef] = [
    ToolDef(
        name="notes_search",
        description="Full-text search in the owner's notes (any language). Returns paths, "
                    "headings and snippets; then use notes_read.",
        input_schema=_obj({
            "query": {"type": "string", "description": "Words to look for."},
            "folder": {"type": "string", "description": "Limit to this folder, e.g. 'AI'."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 8},
        }, ["query"]),
        effect="read", annotations={"readOnlyHint": True}),
    ToolDef(
        name="notes_read",
        description="Read one note. Optional line range like '10-40' for long notes.",
        input_schema=_obj({
            "path": _PATH,
            "range": {"type": "string", "description": "Line range 'start-end' (1-based)."},
        }, ["path"]),
        effect="read", annotations={"readOnlyHint": True}),
    ToolDef(
        name="notes_write",
        description="Create or change a note; every write is a git commit that can be "
                    "reverted. mode: create (new note), replace (whole content), append "
                    "(add to the end), patch (replace old_text, which must occur once, "
                    "with content).",
        input_schema=_obj({
            "path": _PATH,
            "content": {"type": "string", "description": "Markdown text."},
            "mode": {"type": "string", "enum": list(WRITE_MODES), "default": "create"},
            "old_text": {"type": "string", "description": "mode=patch only: exact text "
                         "to replace."},
        }, ["path", "content"]),
        effect="write", annotations={"readOnlyHint": False, "destructiveHint": False}),
    ToolDef(
        name="notes_list",
        description="List notes and folders in a folder (root when omitted).",
        input_schema=_obj({
            "folder": {"type": "string", "description": "Folder path, e.g. 'AI'."},
            "recursive": {"type": "boolean", "default": False},
        }, []),
        effect="read", annotations={"readOnlyHint": True}),
    ToolDef(
        name="notes_move",
        description="Move or rename a note, or a whole folder with recursive=true (one git "
                    "commit either way).",
        input_schema=_obj({"from": _PATH, "to": _PATH, "recursive": _RECURSIVE},
                          ["from", "to"]),
        effect="write", annotations={"readOnlyHint": False, "destructiveHint": False}),
    ToolDef(
        name="notes_delete",
        description="Delete a note, or a whole folder with recursive=true (one git commit "
                    "either way). It can be brought back: notes_history on the path shows "
                    "the delete commit, notes_revert(sha) restores it.",
        input_schema=_obj({"path": _PATH, "recursive": _RECURSIVE}, ["path"]),
        effect="write", annotations={"readOnlyHint": False, "destructiveHint": True}),
    ToolDef(
        name="notes_history",
        description="Git history of a note or folder: commit ids, times, authors.",
        input_schema=_obj({
            "path": _PATH,
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
        }, ["path"]),
        effect="read", annotations={"readOnlyHint": True}),
    ToolDef(
        name="notes_revert",
        description="Undo one earlier note commit (from notes_history) with a new commit.",
        input_schema=_obj({"sha": {"type": "string", "description": "Commit id."}}, ["sha"]),
        effect="write", annotations={"readOnlyHint": False, "destructiveHint": False}),
]

Handler = Callable[[dict[str, Any], CallContext], Awaitable[dict[str, Any]]]


class NotesProvider:
    id: str = PROVIDER_ID
    namespace: str = NAMESPACE
    kind: Literal["builtin", "remote", "runner"] = "builtin"

    def __init__(self, service: NotesService) -> None:
        self.service = service
        # ADR 0096: owner permissions and the approvals module's ``RequestSubject``
        self.public_url = ""
        self.permissions: Callable[[], Any] = lambda: None
        self.owner_requests: Callable[[], Any] = lambda: None
        self._callbacks: list[ToolsChangedCallback] = []
        self._handlers: dict[str, Handler] = {
            "notes_search": self._search, "notes_read": self._read,
            "notes_write": self._write, "notes_list": self._list,
            "notes_move": self._move, "notes_history": self._history,
            "notes_revert": self._revert, "notes_delete": self._delete,
        }

    async def list_tools(self) -> list[ToolDef]:
        return list(TOOLS)

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self._callbacks.append(cb)  # the notes tool set is static

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        handler = self._handlers.get(name)
        if handler is None:
            return _error("unknown_tool", f"unknown notes tool: {name}")
        if not isinstance(args, dict):
            return _error("invalid_argument", "arguments must be an object")
        try:
            data = await handler(args, ctx)
        except NotesError as exc:
            return _error(exc.code, exc.message, exc.extra)
        except (KeyError, TypeError, ValueError) as exc:
            return _error("invalid_argument", f"bad arguments for {name}: {exc}")
        return ToolResult.text(_render(name, data), structured=data)

    # ---- handlers
    async def _search(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self.service.search(ctx.principal, _str(a, "query"),
                                         folder=a.get("folder"), limit=int(a.get("limit", 8)),
                                         device=ctx.device, device_ids=_device_ids(ctx))

    async def _read(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self.service.read(ctx.principal, _str(a, "path"), range_=a.get("range"),
                                       device=ctx.device, device_ids=_device_ids(ctx))

    async def _write(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self.service.write(ctx, _str(a, "path"), _str(a, "content", empty=True),
                                        str(a.get("mode") or "create"),
                                        old_text=a.get("old_text"))

    async def _list(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self.service.list(ctx.principal, a.get("folder"),
                                       recursive=bool(a.get("recursive", False)))

    async def _move(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self.service.move(ctx, _str(a, "from"), _str(a, "to"),
                                       recursive=a.get("recursive") is True)

    async def _delete(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        from selfmcp_server.modules.permissions import allows

        path = _str(a, "path")
        recursive = a.get("recursive") is True
        reqs = self.owner_requests()
        if ctx.principal.is_owner and reqs is not None \
                and not allows(self.permissions(), ctx.principal, "notes.delete"):
            # the owner set deletes to "ask" (ADR 0096): nothing is deleted until approved
            req = reqs.create("notes.delete", {"path": path, "ctx": ctx, "recursive": recursive,
                                               "client": ctx.principal.client_label})
            return {"status": "pending_approval", "path": path, "request_id": req.id,
                    "approve_url": f"{self.public_url.rstrip('/')}/i/{req.id}"}
        return await self.service.delete(ctx, path, recursive=recursive)

    async def _history(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self.service.history(ctx.principal, _str(a, "path"),
                                          limit=int(a.get("limit", 20)))

    async def _revert(self, a: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self.service.revert(ctx, _str(a, "sha"))


def find_notes_provider(providers: Any) -> NotesProvider | None:
    """The builtin ``NotesProvider`` in a provider list, also when another module wrapped
    it (e.g. ``modules.spaces.NotesGuard``, which keeps the wrapped one as ``inner``)."""
    for p in providers or ():
        for _ in range(4):
            if isinstance(p, NotesProvider):
                return p
            p = getattr(p, "inner", None)
            if p is None:
                break
    return None


def _str(a: dict[str, Any], key: str, *, empty: bool = False) -> str:
    value = a.get(key)
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise NotesError("invalid_argument", f"'{key}' must be a non-empty string")
    return value


def _device_ids(ctx: CallContext) -> dict[str, str]:
    """Owner device names -> ids, so ``applies_to: [device:<name>]`` resolves (ARCH §5.5):
    the call's device plus the other devices in the verified token's claims."""
    from selfmcp_server.devices.identity import other_devices_from_token

    devices = [*([ctx.device] if ctx.device is not None else []),
               *(other_devices_from_token() if ctx.principal.is_owner else [])]
    return {d.name: str(d.id) for d in devices if not d.revoked}


def _applies_note(d: dict[str, Any]) -> str:
    if d.get("applies") is False:
        missing = ", ".join(d.get("missing") or [])
        return f" (not on this device{': missing ' + missing if missing else ''})"
    if "applies" in d and d["applies"] is None:
        return " (unknown on this device: no facts reported)"
    return ""


def _error(code: str, message: str, extra: dict[str, Any] | None = None) -> ToolResult:
    return ToolResult.text(f"Error ({code}): {message}",
                           structured={"error": code, "message": message, **(extra or {})},
                           is_error=True)


def _render(name: str, d: dict[str, Any]) -> str:
    """Compact model-facing text; ``structured`` carries the same data."""
    if name == "notes_read":
        head = f"{d['path']} (lines {d['start_line']}-{d['end_line']} of {d['total_lines']}"
        head += ", truncated: use range for the rest)" if d["truncated"] else ")"
        return f"{head}{_applies_note(d)}\n\n{d['content']}"
    if name == "notes_search":
        if not d["hits"]:
            return "No matching notes."
        return "\n".join(f"- {h['path']}" + (f" # {h['heading']}" if h["heading"] else "")
                         + _applies_note(h) + f": {h['snippet']}" for h in d["hits"])
    if name == "notes_list":
        lines = [e["path"] for e in d["entries"]] or ["(empty)"]
        return "\n".join(lines) + ("\n(truncated)" if d["truncated"] else "")
    if name == "notes_write":
        if not d["changed"]:
            return f"No change: {d['path']} already has this content."
        return f"Saved {d['path']} (commit {d['note_commit'][:12]})."
    if name == "notes_move":
        if d.get("folder"):
            return (f"Moved folder {d['from']} -> {d['to']} ({d['files']} files"
                    + (f", commit {d['note_commit'][:12]})." if d["note_commit"] else ")."))
        return f"Moved {d['from']} -> {d['to']} (commit {d['note_commit'][:12]})."
    if name == "notes_delete" and d.get("status") == "pending_approval":
        return (f"NOT DELETED YET: the owner must approve. Tell the owner: \"Approve here: "
                f"{d['approve_url']}\".")
    if name == "notes_delete":
        if d.get("folder") and not d["note_commit"]:
            return f"Deleted the empty folder {d['path']}."
        what = f"folder {d['path']} ({d['files']} files)" if d.get("folder") else d["path"]
        return (f"Deleted {what} (commit {d['note_commit'][:12]}; notes_revert with "
                "this commit brings it back).")
    if name == "notes_revert":
        if not d["changed"]:
            return "Nothing to revert: the content is already as before that commit."
        return f"Reverted {d['reverted'][:12]} (new commit {d['note_commit'][:12]})."
    return json.dumps(d, ensure_ascii=False, default=str)

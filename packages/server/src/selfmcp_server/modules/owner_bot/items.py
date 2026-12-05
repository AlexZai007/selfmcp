"""What is waiting in the Inbox, as the owner bot sees it (ADR 0102).

Approval items are found through the approvals module's subjects (``/i/<id>``: drafts,
installs, updates, owner requests, vault reveals), so the bot shows exactly what the
approve page shows: core-written titles and labels, scrubbed and clipped values, never a
secret. Notices and upstream questions come from the Inbox store and only get "Open in
panel" (and "Dismiss" for a notice).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from selfmcp_server.connectors.notify.model import plain_line
from selfmcp_server.modules.owner_bot.state import class_of

log = logging.getLogger(__name__)

MAX_ROWS = 8
MAX_VALUE = 200
MAX_TEXT = 1500
ASKED_LABELS = ("asked by", "requested by")
CONSEQUENCE = {
    "send": "Approve sends it exactly as shown.",
    "reveal": "Approve gives the value to the AI that asked. It is never sent here.",
    "mcp": "Approve changes your MCPs.",
    "notes": "Approve deletes the note. It can be restored from the note history.",
    "vault_edit": "Approve changes your vault.",
    "permissions": "Approve gives your AI more power.",
}
NOTICE_TITLES = {
    "upstream.question": "An MCP has a question",
    "draft.expiring": "A draft expires soon",
    "draft.expired": "A draft expired unsent",
    "vault.locked": "The vault locked",
    "connector.error": "An MCP needs attention",
    "connector.update": "An MCP update is waiting",
    "auth.new_network": "An AI client connected from a new network",
    "device.pending": "A device waits for registration",
    "catalog.effects": "Tool effects wait for your review",
    "catalog.hold": "A tool is on hold until you review it",
    "scaffold.install": "An MCP your AI wrote waits for review",
    "update.failed": "An update failed and needs your attention",
    "update.rolled_back": "An update did not work and the server went back",
}


@dataclass(frozen=True)
class Item:
    id: str
    kind: Literal["approval", "notice", "question"]
    text: str
    open_path: str
    action: str | None = None


def _one(value: Any, limit: int = MAX_VALUE) -> str:
    text = plain_line(str(value))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def render_pending(pending: Any) -> str:
    """Plain text (no markup: nothing in it is ever parsed by Telegram)."""
    lines = [_one(pending.title, 120)]
    rows = list(pending.summary or ())
    asked = [v for k, v in rows if k.lower() in ASKED_LABELS]
    data = getattr(pending, "data", None)
    pid_raw = getattr(data, "principal_id", None)
    if not asked and pid_raw is not None:
        pid = str(pid_raw)
        asked = ["a guest with a share link" if pid.startswith("guest") else "your AI"]
    if asked:
        lines.append("Asked by: " + _one(asked[0], 80))
    for label, value in rows:
        if label.lower() in ASKED_LABELS:
            continue
        if len(lines) > MAX_ROWS:
            break
        lines.append(f"{_one(label, 40)}: {_one(value)}")
    args = list(getattr(pending, "args", ()) or ())
    for row in args[:6]:
        lines.append(f"{_one(row.name, 50)}: {_one(row.shown)}")
    if len(args) > 6:
        lines.append(f"(+{len(args) - 6} more in the panel)")
    if pending.warning:
        lines.append("⚠ " + _one(pending.warning, 300))
    cls = class_of(pending.action)
    if cls in CONSEQUENCE:
        lines.append(CONSEQUENCE[cls])
    text = "\n".join(lines)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…"


@dataclass
class Sources:
    """Callables, so modules registered later still count."""

    subjects: Callable[[], Any] = lambda: None  # approvals ``SubjectRegistry``
    requests: Callable[[], Any] = lambda: None  # approvals ``RequestSubject``
    outbox: Callable[[], Any] = lambda: None
    connectors: Callable[[], Any] = lambda: None  # ``ConnectorModule``
    vault: Callable[[], Any] = lambda: None  # ``modules.vault.VaultService``
    inbox: Callable[[], Any] = lambda: None

    async def _approval_ids(self) -> list[str]:
        ids: list[str] = []

        async def part(name: str, fn: Callable[[], Any]) -> None:
            try:
                await fn()
            except Exception as exc:  # one broken backend must not stop the others
                log.warning("owner bot: source failed", extra={"fields": {
                    "event": "owner_bot_source_failed", "source": name,
                    "error": type(exc).__name__}})

        async def drafts() -> None:
            ob = self.outbox()
            if ob is not None and hasattr(ob, "list"):
                ids.extend(d.id for d in await ob.list("pending", 50))

        async def connectors() -> None:
            mod = self.connectors()
            if mod is None:
                return
            review = getattr(mod, "review", None)
            if review is not None:
                ids.extend(d.id for d in await review.drafts.all()
                           if d.status == "pending" and d.outcome == "draft")
            reg = getattr(mod, "registry", None)
            if reg is not None:
                ids.extend(f"u_{u.id}" for u in await reg.store.updates(status="pending"))

        async def requests() -> None:
            reqs = self.requests()
            if reqs is not None:
                ids.extend(k for k, r in list(reqs.rows.items()) if r.status == "pending")

        async def reveals() -> None:
            svc = self.vault()
            if svc is not None:
                ids.extend(k for k, r in list(svc.requests.items()) if r.status == "pending")

        await part("drafts", drafts)
        await part("connectors", connectors)
        await part("requests", requests)
        await part("vault", reveals)
        return list(dict.fromkeys(ids))

    async def find(self, item_id: str) -> tuple[Any, Any] | None:
        reg = self.subjects()
        return None if reg is None else await reg.find(item_id)

    async def pending(self) -> list[Item]:
        out: list[Item] = []
        for iid in await self._approval_ids():
            try:
                got = await self.find(iid)
            except Exception:
                got = None
            if got is None:
                continue
            _subject, pending = got
            out.append(Item(pending.id, "approval", render_pending(pending),
                            f"/i/{pending.id}", pending.action))
        inbox = self.inbox()
        if inbox is not None:
            try:
                rows = await inbox.list(status="pending", kinds=["notice", "question"],
                                        limit=50)
            except Exception:
                rows = []
            for it in rows:
                if it.kind == "question":
                    text = ("An MCP has a question for you\n"
                            "Answer it in the panel (Inbox).")
                    out.append(Item(it.id, "question", text, "/panel/inbox"))
                else:
                    title = NOTICE_TITLES.get(str(it.topic), "Notice")
                    # the notice body stays in the panel: parts of it may come from an MCP
                    extra = f"\nMCP: {_one(it.upstream_id, 60)}" if it.upstream_id else ""
                    out.append(Item(it.id, "notice", title + extra +
                                    "\nDetails and what to do: panel → Inbox.",
                                    "/panel/inbox"))
        return out

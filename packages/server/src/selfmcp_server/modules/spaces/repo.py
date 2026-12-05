"""Storage seam of the spaces module: ``SpaceRepo`` and its in-memory implementation.

Policy (validation, scope, quotas) lives in ``service.py``/``thread.py``; a repo only
stores rows. ``sql.py`` is the Postgres implementation over the 0011 tables.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

from selfmcp_core.contracts.spaces import (
    Author,
    Provenance,
    ProvenanceMap,
    ShareLink,
    Space,
    SpaceItem,
    ThreadMessage,
)


@dataclass(frozen=True)
class RevokeCounts:
    newly_revoked: bool
    drafts_rejected: int
    jobs_cancelled: int
    tokens_revoked: int


@dataclass(frozen=True)
class GuestInfo:
    """A guest of one link (owner views). ``display_name`` is the stored safe name."""

    principal_id: str
    link_id: uuid.UUID
    display_name: str | None = None
    verified: bool = False
    first_seen: datetime | None = None
    last_seen: datetime | None = None


@dataclass(frozen=True)
class DraftUsage:
    pending: int
    created_since: int


@dataclass(frozen=True)
class GuestCallRow:
    """One guest ``tool_call`` row of a space for the Share screen (ADR 0093)."""

    ts: datetime
    principal_id: str
    link_id: uuid.UUID | None
    tool: str
    status: str
    draft_id: str | None = None


class SpaceRepo(Protocol):
    # spaces and items
    async def insert_space(self, space: Space) -> None: ...
    async def get_space(self, space_id: uuid.UUID) -> Space | None: ...
    async def list_spaces(self) -> list[Space]: ...
    async def update_space(self, space: Space) -> bool: ...
    async def archive_space(self, space_id: uuid.UUID, now: datetime) -> bool: ...
    async def add_item(self, item: SpaceItem) -> bool: ...
    async def remove_item(self, item: SpaceItem) -> bool: ...
    async def items(self, space_id: uuid.UUID) -> list[SpaceItem]: ...

    # links
    async def insert_link(self, link: ShareLink, token_hash: bytes) -> None: ...
    async def get_link(self, link_id: uuid.UUID) -> ShareLink | None: ...
    async def link_by_hash(self, token_hash: bytes) -> ShareLink | None: ...
    async def list_links(self, space_id: uuid.UUID) -> list[ShareLink]: ...
    async def set_token_hash(self, link_id: uuid.UUID, token_hash: bytes,
                             now: datetime) -> bool: ...
    async def update_link(self, link: ShareLink) -> bool: ...
    async def touch_link(self, link_id: uuid.UUID, now: datetime) -> None: ...
    async def revoke_link(self, link_id: uuid.UUID, now: datetime,
                          actor: str) -> RevokeCounts | None: ...
    async def scope_rows(self, link_id: uuid.UUID, guest_id: uuid.UUID
                         ) -> tuple[ShareLink, Space, list[SpaceItem]] | None:
        """Link, its (non-archived) space and items, only when ``guest_id`` is a guest of
        that link. One read per call: there is no cache (G22)."""
        ...

    async def anonymous_guest(self, link_id: uuid.UUID) -> uuid.UUID: ...
    async def list_guests(self, link_id: uuid.UUID) -> list[GuestInfo]: ...
    async def guest(self, guest_id: uuid.UUID) -> GuestInfo | None: ...
    async def guest_paths(self, space_id: uuid.UUID) -> list[str]: ...
    async def draft_usage(self, link_id: uuid.UUID, since: datetime) -> DraftUsage: ...
    async def activity(self, space_id: uuid.UUID, limit: int) -> list[GuestCallRow]: ...

    # thread
    async def insert_message(self, msg: ThreadMessage, *, link_id: uuid.UUID | None,
                             call_id: str | None) -> None: ...
    async def messages(self, space_id: uuid.UUID, since: datetime | None,
                       limit: int) -> list[ThreadMessage]: ...
    async def count_posts(self, author_id: str, since: datetime) -> int: ...

    # provenance
    async def mark(self, path: str, space_id: uuid.UUID, principal_id: str, commit: str,
                   now: datetime) -> None: ...
    async def lookup(self, paths: Sequence[str]) -> ProvenanceMap: ...
    async def clear(self, path: str, actor: str, now: datetime) -> bool: ...
    async def carry(self, src: str, dst: str, now: datetime) -> bool:
        """Copy ``src``'s live guest mark to ``dst`` (a move keeps provenance, G18);
        False when ``src`` has none."""
        ...
    async def lookup_under(self, folders: Sequence[str]) -> ProvenanceMap:
        """``folder/`` -> a live guest mark of some path inside it (folder names a guest
        may have chosen)."""
        ...


@dataclass
class _ProvRow:
    space_id: uuid.UUID
    principal_id: str
    first_commit: str
    last_commit: str
    cleared_at: datetime | None = None
    cleared_by: str | None = None


@dataclass
class MemorySpaceRepo:
    """``SELFMCP_USE_FAKES=1`` and unit tests. Drafts and jobs per link are plain lists
    (the outbox and job tables are not in memory here)."""

    spaces: dict[uuid.UUID, Space] = field(default_factory=dict)
    archived: set[uuid.UUID] = field(default_factory=set)
    item_rows: dict[uuid.UUID, list[SpaceItem]] = field(default_factory=dict)
    links: dict[uuid.UUID, ShareLink] = field(default_factory=dict)
    hashes: dict[uuid.UUID, bytes] = field(default_factory=dict)
    # guest id -> (link id, anonymous)
    guests: dict[uuid.UUID, tuple[uuid.UUID, bool]] = field(default_factory=dict)
    names: dict[uuid.UUID, str] = field(default_factory=dict)
    pending_drafts: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    drafts_created: dict[uuid.UUID, list[datetime]] = field(default_factory=dict)
    running_jobs: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    guest_tokens: dict[uuid.UUID, int] = field(default_factory=dict)
    msgs: list[tuple[ThreadMessage, uuid.UUID | None, str | None]] = field(default_factory=list)
    prov: dict[str, _ProvRow] = field(default_factory=dict)
    # The outbox's ``MemoryDraftStore`` when both run in memory (bound by ``register``):
    # guest drafts are then counted and rejected by ``link_id`` like the SQL repo does.
    drafts: Any = None

    def _outbox_rows(self, link_id: uuid.UUID) -> list[Any]:
        rows = getattr(self.drafts, "rows", None) or {}
        return [r for r in rows.values() if getattr(r, "link_id", None) == link_id]

    # ---- spaces and items
    async def insert_space(self, space: Space) -> None:
        self.spaces[space.id] = space
        self.item_rows.setdefault(space.id, [])

    async def get_space(self, space_id: uuid.UUID) -> Space | None:
        return None if space_id in self.archived else self.spaces.get(space_id)

    async def list_spaces(self) -> list[Space]:
        return [s for s in self.spaces.values() if s.id not in self.archived]

    async def update_space(self, space: Space) -> bool:
        if space.id not in self.spaces or space.id in self.archived:
            return False
        self.spaces[space.id] = space
        return True

    async def archive_space(self, space_id: uuid.UUID, now: datetime) -> bool:
        if space_id not in self.spaces or space_id in self.archived:
            return False
        self.archived.add(space_id)
        return True

    async def add_item(self, item: SpaceItem) -> bool:
        rows = self.item_rows.setdefault(item.space_id, [])
        if item in rows:
            return False
        rows.append(item)
        return True

    async def remove_item(self, item: SpaceItem) -> bool:
        rows = self.item_rows.get(item.space_id, [])
        if item not in rows:
            return False
        rows.remove(item)
        return True

    async def items(self, space_id: uuid.UUID) -> list[SpaceItem]:
        return list(self.item_rows.get(space_id, []))

    # ---- links
    async def insert_link(self, link: ShareLink, token_hash: bytes) -> None:
        self.links[link.id] = link
        self.hashes[link.id] = token_hash

    async def get_link(self, link_id: uuid.UUID) -> ShareLink | None:
        return self.links.get(link_id)

    async def link_by_hash(self, token_hash: bytes) -> ShareLink | None:
        for lid, h in self.hashes.items():
            if h == token_hash:
                return self.links.get(lid)
        return None

    async def list_links(self, space_id: uuid.UUID) -> list[ShareLink]:
        return sorted((lk for lk in self.links.values() if lk.space_id == space_id),
                      key=lambda lk: lk.created_at)

    async def set_token_hash(self, link_id: uuid.UUID, token_hash: bytes,
                             now: datetime) -> bool:
        if link_id not in self.links:
            return False
        self.hashes[link_id] = token_hash
        return True

    async def update_link(self, link: ShareLink) -> bool:
        if link.id not in self.links:
            return False
        self.links[link.id] = link
        return True

    async def touch_link(self, link_id: uuid.UUID, now: datetime) -> None:
        link = self.links.get(link_id)
        if link is not None:
            self.links[link_id] = replace(link, last_used_at=now)

    async def revoke_link(self, link_id: uuid.UUID, now: datetime,
                          actor: str) -> RevokeCounts | None:
        link = self.links.get(link_id)
        if link is None:
            return None
        newly = link.revoked_at is None
        if newly:
            self.links[link_id] = replace(link, revoked_at=now)
        rejected = 0
        for row in self._outbox_rows(link_id):
            if row.status == "pending":
                row.status, row.decided_at = "rejected", now
                row.decided_by = f"{actor} (link revoked)"
                rejected += 1
        if self.drafts is not None and hasattr(self.drafts, "dead_links"):
            self.drafts.dead_links.add(link_id)
        return RevokeCounts(newly, rejected + len(self.pending_drafts.pop(link_id, [])),
                            len(self.running_jobs.pop(link_id, [])),
                            self.guest_tokens.pop(link_id, 0))

    async def scope_rows(self, link_id: uuid.UUID, guest_id: uuid.UUID
                         ) -> tuple[ShareLink, Space, list[SpaceItem]] | None:
        g = self.guests.get(guest_id)
        link = self.links.get(link_id)
        if g is None or g[0] != link_id or link is None:
            return None
        space = await self.get_space(link.space_id)
        if space is None:
            return None
        return link, space, await self.items(space.id)

    async def anonymous_guest(self, link_id: uuid.UUID) -> uuid.UUID:
        for gid, (lid, anon) in self.guests.items():
            if lid == link_id and anon:
                return gid
        gid = uuid.uuid4()
        self.guests[gid] = (link_id, True)
        return gid

    def add_guest(self, link_id: uuid.UUID, display_name: str | None = None) -> uuid.UUID:
        """A verified guest (WS-Auth creates these in Postgres)."""
        gid = uuid.uuid4()
        self.guests[gid] = (link_id, False)
        if display_name is not None:
            self.names[gid] = display_name
        return gid

    def _info(self, gid: uuid.UUID) -> GuestInfo:
        lid, anon = self.guests[gid]
        return GuestInfo(f"guest:{gid}", lid, self.names.get(gid), not anon)

    async def list_guests(self, link_id: uuid.UUID) -> list[GuestInfo]:
        return [self._info(g) for g, (lid, _) in self.guests.items() if lid == link_id]

    async def guest(self, guest_id: uuid.UUID) -> GuestInfo | None:
        return self._info(guest_id) if guest_id in self.guests else None

    async def guest_paths(self, space_id: uuid.UUID) -> list[str]:
        return sorted(p for p, r in self.prov.items()
                      if r.space_id == space_id and r.cleared_at is None)

    async def activity(self, space_id: uuid.UUID, limit: int) -> list[GuestCallRow]:
        return []  # the call log is Postgres-only

    async def draft_usage(self, link_id: uuid.UUID, since: datetime) -> DraftUsage:
        rows = self._outbox_rows(link_id)
        return DraftUsage(
            len(self.pending_drafts.get(link_id, []))
            + sum(1 for r in rows if r.status == "pending"),
            sum(1 for t in self.drafts_created.get(link_id, []) if t >= since)
            + sum(1 for r in rows if r.created_at >= since))

    # ---- thread
    async def insert_message(self, msg: ThreadMessage, *, link_id: uuid.UUID | None,
                             call_id: str | None) -> None:
        self.msgs.append((msg, link_id, call_id))

    async def messages(self, space_id: uuid.UUID, since: datetime | None,
                       limit: int) -> list[ThreadMessage]:
        out = [m for m, _, _ in self.msgs
               if m.space_id == space_id and (since is None or m.created_at > since)]
        return out[-limit:] if limit > 0 else []

    async def count_posts(self, author_id: str, since: datetime) -> int:
        return sum(1 for m, _, _ in self.msgs
                   if m.author.id == author_id and m.created_at >= since)

    # ---- provenance
    async def mark(self, path: str, space_id: uuid.UUID, principal_id: str, commit: str,
                   now: datetime) -> None:
        row = self.prov.get(path)
        if row is None:
            self.prov[path] = _ProvRow(space_id, principal_id, commit, commit)
        else:  # a new guest write re-taints a cleared path
            row.space_id, row.principal_id, row.last_commit = space_id, principal_id, commit
            row.cleared_at = row.cleared_by = None

    async def lookup(self, paths: Sequence[str]) -> ProvenanceMap:
        return {p: Provenance("guest", r.principal_id) for p in paths
                if (r := self.prov.get(p)) is not None and r.cleared_at is None}

    async def clear(self, path: str, actor: str, now: datetime) -> bool:
        row = self.prov.get(path)
        if row is None or row.cleared_at is not None:
            return False
        row.cleared_at, row.cleared_by = now, actor
        return True

    async def carry(self, src: str, dst: str, now: datetime) -> bool:
        row = self.prov.get(src)
        if row is None or row.cleared_at is not None:
            return False
        await self.mark(dst, row.space_id, row.principal_id, row.last_commit, now)
        return True

    async def lookup_under(self, folders: Sequence[str]) -> ProvenanceMap:
        out: dict[str, Provenance] = {}
        for f in folders:
            pre = f.rstrip("/") + "/"
            for p, r in sorted(self.prov.items()):
                if r.cleared_at is None and p.startswith(pre):
                    out[f] = Provenance("guest", r.principal_id)
                    break
        return out


def message_from_row(*, id: uuid.UUID, space_id: uuid.UUID, author_kind: str,
                     author_id: str, author_label: str, text: str, mentions: Sequence[str],
                     task_state: str | None, created_at: datetime) -> ThreadMessage:
    kind = author_kind if author_kind in ("owner", "owner-agent", "guest") else "guest"
    task = task_state if task_state in ("open", "done") else None
    return ThreadMessage(id, space_id, Author(kind, author_id, author_label),  # type: ignore[arg-type]
                         text, tuple(mentions), task, created_at)  # type: ignore[arg-type]

"""Postgres ``SpaceRepo`` over the 0011 tables (``space``, ``space_item``, ``share_link``,
``guest``, ``space_message``, ``note_provenance``).

Revoke is one transaction: the link row, its guests' tokens (``guest_token``), its pending
drafts (``outbox.link_id`` -> ``rejected``) and its guests' running jobs
(``job.principal_id`` -> ``interrupted``) change together (G22).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from selfmcp_core.contracts.auth import GUEST_PREFIX
from selfmcp_core.contracts.spaces import (
    LinkPerms,
    PermsError,
    Provenance,
    ProvenanceMap,
    ShareLink,
    Space,
    SpaceItem,
    ThreadMessage,
)
from selfmcp_core.db.models import Job, OutboxDraft, ToolCall
from selfmcp_core.db.models.spaces import (
    GuestRow,
    GuestToken,
    NoteProvenanceRow,
    ShareLinkRow,
    SpaceItemRow,
    SpaceMessageRow,
    SpaceRow,
)
from selfmcp_server.modules.spaces.repo import (
    DraftUsage,
    GuestCallRow,
    GuestInfo,
    RevokeCounts,
    message_from_row,
)

_FAIL_CLOSED = LinkPerms(notes="none", files="none", thread="none")


def _space(r: SpaceRow) -> Space:
    return Space(r.id, r.title, r.description, r.conventions, r.who_is_who, r.fed_group_id)


def _link(r: ShareLinkRow) -> ShareLink:
    try:
        perms = LinkPerms.from_json(r.perms_json or {})
    except PermsError:
        perms = _FAIL_CLOSED  # a broken stored row grants nothing
    return ShareLink(id=r.id, space_id=r.space_id, label=r.label, perms=perms,
                     require_login=r.require_login, created_at=r.created_at,
                     expires_at=r.expires_at, revoked_at=r.revoked_at,
                     allowed_emails=tuple(r.allowed_emails or ()),
                     last_used_at=r.last_used_at)


def _msg(r: SpaceMessageRow) -> ThreadMessage:
    return message_from_row(id=r.id, space_id=r.space_id, author_kind=r.author_kind,
                            author_id=r.author_id, author_label=r.author_label, text=r.text,
                            mentions=r.mentions or (), task_state=r.task_state,
                            created_at=r.created_at)


class SqlSpaceRepo:
    def __init__(self, sessions: Callable[[], Any]) -> None:
        self._sessions = sessions  # () -> async_sessionmaker

    # ---- spaces and items
    async def insert_space(self, space: Space) -> None:
        async with self._sessions()() as s, s.begin():
            s.add(SpaceRow(id=space.id, title=space.title, description=space.description,
                           conventions=space.conventions, who_is_who=space.who_is_who,
                           fed_group_id=space.fed_group_id))

    async def get_space(self, space_id: uuid.UUID) -> Space | None:
        async with self._sessions()() as s:
            row = await s.get(SpaceRow, space_id)
            return _space(row) if row is not None and row.archived_at is None else None

    async def list_spaces(self) -> list[Space]:
        async with self._sessions()() as s:
            rows = (await s.execute(select(SpaceRow).where(SpaceRow.archived_at.is_(None))
                                    .order_by(SpaceRow.created_at))).scalars()
            return [_space(r) for r in rows]

    async def update_space(self, space: Space) -> bool:
        async with self._sessions()() as s, s.begin():
            res = await s.execute(
                update(SpaceRow).where(SpaceRow.id == space.id, SpaceRow.archived_at.is_(None))
                .values(title=space.title, description=space.description,
                        conventions=space.conventions, who_is_who=space.who_is_who))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def archive_space(self, space_id: uuid.UUID, now: datetime) -> bool:
        async with self._sessions()() as s, s.begin():
            res = await s.execute(
                update(SpaceRow).where(SpaceRow.id == space_id, SpaceRow.archived_at.is_(None))
                .values(archived_at=now))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def add_item(self, item: SpaceItem) -> bool:
        async with self._sessions()() as s, s.begin():
            res = await s.execute(
                pg_insert(SpaceItemRow).values(space_id=item.space_id, kind=item.kind,
                                               ref=item.ref)
                .on_conflict_do_nothing(index_elements=["space_id", "kind", "ref"]))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def remove_item(self, item: SpaceItem) -> bool:
        async with self._sessions()() as s, s.begin():
            res = await s.execute(delete(SpaceItemRow).where(
                SpaceItemRow.space_id == item.space_id, SpaceItemRow.kind == item.kind,
                SpaceItemRow.ref == item.ref))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def items(self, space_id: uuid.UUID) -> list[SpaceItem]:
        async with self._sessions()() as s:
            return await self._items(s, space_id)

    @staticmethod
    async def _items(s: Any, space_id: uuid.UUID) -> list[SpaceItem]:
        rows = (await s.execute(select(SpaceItemRow).where(SpaceItemRow.space_id == space_id)
                                .order_by(SpaceItemRow.created_at))).scalars()
        return [SpaceItem(r.space_id, r.kind, r.ref) for r in rows]

    # ---- links
    async def insert_link(self, link: ShareLink, token_hash: bytes) -> None:
        async with self._sessions()() as s, s.begin():
            s.add(ShareLinkRow(id=link.id, space_id=link.space_id, token_hash=token_hash,
                               label=link.label, perms_json=link.perms.to_json(),
                               require_login=link.require_login,
                               allowed_emails=list(link.allowed_emails),
                               created_at=link.created_at, expires_at=link.expires_at))

    async def get_link(self, link_id: uuid.UUID) -> ShareLink | None:
        async with self._sessions()() as s:
            row = await s.get(ShareLinkRow, link_id)
            return _link(row) if row is not None else None

    async def link_by_hash(self, token_hash: bytes) -> ShareLink | None:
        async with self._sessions()() as s:
            row = (await s.execute(select(ShareLinkRow)
                                   .where(ShareLinkRow.token_hash == token_hash))).scalar()
            return _link(row) if row is not None else None

    async def list_links(self, space_id: uuid.UUID) -> list[ShareLink]:
        async with self._sessions()() as s:
            rows = (await s.execute(select(ShareLinkRow)
                                    .where(ShareLinkRow.space_id == space_id)
                                    .order_by(ShareLinkRow.created_at))).scalars()
            return [_link(r) for r in rows]

    async def set_token_hash(self, link_id: uuid.UUID, token_hash: bytes,
                             now: datetime) -> bool:
        async with self._sessions()() as s, s.begin():
            res = await s.execute(update(ShareLinkRow).where(ShareLinkRow.id == link_id)
                                  .values(token_hash=token_hash, rotated_at=now))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def update_link(self, link: ShareLink) -> bool:
        async with self._sessions()() as s, s.begin():
            res = await s.execute(
                update(ShareLinkRow).where(ShareLinkRow.id == link.id,
                                           ShareLinkRow.revoked_at.is_(None))
                .values(label=link.label, perms_json=link.perms.to_json(),
                        require_login=link.require_login,
                        allowed_emails=list(link.allowed_emails), expires_at=link.expires_at))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def touch_link(self, link_id: uuid.UUID, now: datetime) -> None:
        async with self._sessions()() as s, s.begin():
            await s.execute(update(ShareLinkRow).where(ShareLinkRow.id == link_id)
                            .values(last_used_at=now))

    async def revoke_link(self, link_id: uuid.UUID, now: datetime,
                          actor: str) -> RevokeCounts | None:
        async with self._sessions()() as s, s.begin():
            row = (await s.execute(select(ShareLinkRow).where(ShareLinkRow.id == link_id)
                                   .with_for_update())).scalar()
            if row is None:
                return None
            newly = row.revoked_at is None
            if newly:
                row.revoked_at, row.revoked_by = now, actor
            toks = await s.execute(
                update(GuestToken).where(GuestToken.link_id == link_id,
                                         GuestToken.revoked_at.is_(None))
                .values(revoked_at=now))
            drafts = await s.execute(
                update(OutboxDraft).where(OutboxDraft.link_id == link_id,
                                          OutboxDraft.status == "pending")
                .values(status="rejected", decided_by=f"{actor} (link revoked)",
                        decided_at=now, approval_method="revoked")
                .returning(OutboxDraft.id))
            n_drafts = len(drafts.all())
            guest_pids = select(func.concat(GUEST_PREFIX, GuestRow.id)).where(
                GuestRow.link_id == link_id).scalar_subquery()
            jobs = await s.execute(
                update(Job).where(Job.status == "running",
                                  Job.principal_id.in_(guest_pids))
                .values(status="interrupted", finished_at=now,
                        error_scrubbed="cancelled: the share link was revoked")
                .returning(Job.id))
            n_jobs = len(jobs.all())
            return RevokeCounts(newly, n_drafts, n_jobs,
                                int(toks.rowcount or 0))  # type: ignore[attr-defined]

    async def scope_rows(self, link_id: uuid.UUID, guest_id: uuid.UUID
                         ) -> tuple[ShareLink, Space, list[SpaceItem]] | None:
        async with self._sessions()() as s:
            row = (await s.execute(
                select(ShareLinkRow, SpaceRow)
                .join(SpaceRow, SpaceRow.id == ShareLinkRow.space_id)
                .join(GuestRow, and_(GuestRow.link_id == ShareLinkRow.id,
                                     GuestRow.id == guest_id))
                .where(ShareLinkRow.id == link_id, SpaceRow.archived_at.is_(None)))).first()
            if row is None:
                return None
            link_row, space_row = row
            return _link(link_row), _space(space_row), await self._items(s, space_row.id)

    async def anonymous_guest(self, link_id: uuid.UUID) -> uuid.UUID:
        async with self._sessions()() as s, s.begin():
            # serialize on the link row: NULL email_hash is not covered by the unique index
            await s.execute(select(ShareLinkRow.id).where(ShareLinkRow.id == link_id)
                            .with_for_update())
            gid = (await s.execute(select(GuestRow.id).where(
                GuestRow.link_id == link_id, GuestRow.email_hash.is_(None)))).scalar()
            if gid is not None:
                return gid  # type: ignore[no-any-return]
            new = GuestRow(link_id=link_id, verified=False)
            s.add(new)
            await s.flush()
            return new.id

    @staticmethod
    def _guest(r: GuestRow) -> GuestInfo:
        return GuestInfo(f"{GUEST_PREFIX}{r.id}", r.link_id, r.display_name,
                         bool(r.verified), r.created_at, r.last_seen_at)

    async def list_guests(self, link_id: uuid.UUID) -> list[GuestInfo]:
        async with self._sessions()() as s:
            rows = (await s.execute(select(GuestRow).where(GuestRow.link_id == link_id)
                                    .order_by(GuestRow.created_at))).scalars()
            return [self._guest(r) for r in rows]

    async def guest(self, guest_id: uuid.UUID) -> GuestInfo | None:
        async with self._sessions()() as s:
            row = await s.get(GuestRow, guest_id)
            return self._guest(row) if row is not None else None

    async def guest_paths(self, space_id: uuid.UUID) -> list[str]:
        async with self._sessions()() as s:
            rows = (await s.execute(select(NoteProvenanceRow.path).where(
                NoteProvenanceRow.space_id == space_id,
                NoteProvenanceRow.cleared_at.is_(None)).order_by(NoteProvenanceRow.path)))
            return [r[0] for r in rows]

    async def activity(self, space_id: uuid.UUID, limit: int) -> list[GuestCallRow]:
        """Guest calls in this space from the call log, newest first (G28)."""
        async with self._sessions()() as s:
            rows = await s.execute(
                select(ToolCall.ts, ToolCall.principal_id, ToolCall.link_id, ToolCall.tool,
                       ToolCall.status, ToolCall.draft_id)
                .where(ToolCall.space_id == space_id, ToolCall.principal_kind == "guest")
                .order_by(ToolCall.ts.desc()).limit(max(1, min(limit, 200))))
            return [GuestCallRow(r.ts, str(r.principal_id or ""), r.link_id, r.tool,
                                 r.status, r.draft_id) for r in rows]

    async def draft_usage(self, link_id: uuid.UUID, since: datetime) -> DraftUsage:
        async with self._sessions()() as s:
            pending = (await s.execute(select(func.count()).select_from(OutboxDraft).where(
                OutboxDraft.link_id == link_id, OutboxDraft.status == "pending"))).scalar()
            recent = (await s.execute(select(func.count()).select_from(OutboxDraft).where(
                OutboxDraft.link_id == link_id, OutboxDraft.created_at >= since))).scalar()
            return DraftUsage(int(pending or 0), int(recent or 0))

    # ---- thread
    async def insert_message(self, msg: ThreadMessage, *, link_id: uuid.UUID | None,
                             call_id: str | None) -> None:
        async with self._sessions()() as s, s.begin():
            s.add(SpaceMessageRow(id=msg.id, space_id=msg.space_id,
                                  author_kind=msg.author.kind, author_id=msg.author.id,
                                  author_label=msg.author.label, text=msg.text,
                                  mentions=list(msg.mentions), task_state=msg.task_state,
                                  link_id=link_id, call_id=call_id,
                                  created_at=msg.created_at))

    async def messages(self, space_id: uuid.UUID, since: datetime | None,
                       limit: int) -> list[ThreadMessage]:
        if limit <= 0:
            return []
        q = select(SpaceMessageRow).where(SpaceMessageRow.space_id == space_id)
        if since is not None:
            q = q.where(SpaceMessageRow.created_at > since)
        q = q.order_by(SpaceMessageRow.created_at.desc(), SpaceMessageRow.id.desc()).limit(limit)
        async with self._sessions()() as s:
            rows = list((await s.execute(q)).scalars())
        return [_msg(r) for r in reversed(rows)]

    async def count_posts(self, author_id: str, since: datetime) -> int:
        async with self._sessions()() as s:
            n = (await s.execute(select(func.count()).select_from(SpaceMessageRow).where(
                SpaceMessageRow.author_id == author_id,
                SpaceMessageRow.created_at >= since))).scalar()
            return int(n or 0)

    # ---- provenance
    async def mark(self, path: str, space_id: uuid.UUID, principal_id: str, commit: str,
                   now: datetime) -> None:
        stmt = pg_insert(NoteProvenanceRow).values(
            path=path, space_id=space_id, principal_id=principal_id, first_commit=commit,
            last_commit=commit, created_at=now, updated_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=["path"],
            set_={"space_id": space_id, "principal_id": principal_id, "last_commit": commit,
                  "updated_at": now, "cleared_at": None, "cleared_by": None})
        async with self._sessions()() as s, s.begin():
            await s.execute(stmt)

    async def lookup(self, paths: Sequence[str]) -> ProvenanceMap:
        if not paths:
            return {}
        async with self._sessions()() as s:
            rows = (await s.execute(select(NoteProvenanceRow.path,
                                           NoteProvenanceRow.principal_id).where(
                NoteProvenanceRow.path.in_(list(set(paths))),
                NoteProvenanceRow.cleared_at.is_(None)))).all()
        return {p: Provenance("guest", pid) for p, pid in rows}

    async def clear(self, path: str, actor: str, now: datetime) -> bool:
        async with self._sessions()() as s, s.begin():
            res = await s.execute(
                update(NoteProvenanceRow).where(NoteProvenanceRow.path == path,
                                                NoteProvenanceRow.cleared_at.is_(None))
                .values(cleared_at=now, cleared_by=actor))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def carry(self, src: str, dst: str, now: datetime) -> bool:
        async with self._sessions()() as s:
            row = (await s.execute(select(NoteProvenanceRow).where(
                NoteProvenanceRow.path == src,
                NoteProvenanceRow.cleared_at.is_(None)))).scalar()
            if row is None:
                return False
            space_id, pid, commit = row.space_id, row.principal_id, row.last_commit
        await self.mark(dst, space_id, pid, commit, now)
        return True

    async def lookup_under(self, folders: Sequence[str]) -> ProvenanceMap:
        out: dict[str, Provenance] = {}
        async with self._sessions()() as s:
            for f in dict.fromkeys(folders):
                pre = f.rstrip("/") + "/"
                pid = (await s.execute(select(NoteProvenanceRow.principal_id).where(
                    NoteProvenanceRow.path.startswith(pre, autoescape=True),
                    NoteProvenanceRow.cleared_at.is_(None)).limit(1))).scalar()
                if pid is not None:
                    out[f] = Provenance("guest", pid)
        return out

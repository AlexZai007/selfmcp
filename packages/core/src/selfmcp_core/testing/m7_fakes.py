"""In-memory fakes of the M7 contracts (ADR 0088): spaces and links, the thread, note
provenance, the per-link registry of open streams and the guest-login mailer.

They implement the *policy* of ``selfmcp_core.contracts.spaces`` (hash-only tokens, one
answer for unknown/expired/revoked links, no scope cache, revoke closes streams and rejects
pending guest drafts), so WS-Spaces, WS-GuestFront, WS-Auth and WS-Panel can be built and
tested against them before the Postgres implementations exist.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.spaces import (
    DEFAULT_LINK_TTL,
    Author,
    LinkGone,
    LinkPerms,
    Provenance,
    ProvenanceMap,
    RevokeReport,
    ShareLink,
    Space,
    SpaceItem,
    SpaceItemKind,
    SpaceScope,
    ThreadMessage,
    build_scope,
    canonical_note_path,
    check_expiry,
    default_require_login,
    new_link_token,
    parse_mentions,
    task_state,
    token_hash,
)
from selfmcp_core.testing.fakes import guest as guest_principal


def _now() -> datetime:
    return datetime.now(UTC)


class FakeLinkRegistry:
    def __init__(self) -> None:
        self._closers: dict[uuid.UUID, list[Callable[[], None]]] = {}

    def register(self, link_id: uuid.UUID, closer: Callable[[], None]) -> Callable[[], None]:
        self._closers.setdefault(link_id, []).append(closer)

        def unregister() -> None:
            lst = self._closers.get(link_id, [])
            if closer in lst:
                lst.remove(closer)
        return unregister

    def revoke(self, link_id: uuid.UUID) -> int:
        closers = self._closers.pop(link_id, [])
        for c in closers:
            c()
        return len(closers)

    def open_count(self, link_id: uuid.UUID) -> int:
        return len(self._closers.get(link_id, []))


@dataclass
class FakeSpaceService:
    """``SpaceService`` plus the owner-side setup calls the panel will have."""

    registry: FakeLinkRegistry = field(default_factory=FakeLinkRegistry)
    clock: Callable[[], datetime] = _now
    spaces: dict[uuid.UUID, Space] = field(default_factory=dict)
    items: dict[uuid.UUID, list[SpaceItem]] = field(default_factory=dict)
    links: dict[uuid.UUID, ShareLink] = field(default_factory=dict)
    by_hash: dict[bytes, uuid.UUID] = field(default_factory=dict)
    # pending guest drafts per link (the outbox's ``link_id``), rejected on revoke
    pending_drafts: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    running_jobs: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    scope_lookups: int = 0  # proves there is no cache: one per call

    # ---- owner setup

    def create_space(self, title: str, *, description: str = "", conventions: str = "",
                     who_is_who: str = "") -> Space:
        s = Space(uuid.uuid4(), title, description, conventions, who_is_who)
        self.spaces[s.id] = s
        self.items[s.id] = []
        return s

    def add_item(self, space_id: uuid.UUID, kind: SpaceItemKind, ref: str) -> SpaceItem:
        if kind == "notes":
            ref = canonical_note_path(ref)
        it = SpaceItem(space_id, kind, ref)
        if it not in self.items[space_id]:
            self.items[space_id].append(it)
        return it

    def create_link(self, space_id: uuid.UUID, *, label: str = "link",
                    perms: LinkPerms | None = None, require_login: bool | None = None,
                    ttl: timedelta = DEFAULT_LINK_TTL,
                    allowed_emails: Sequence[str] = ()) -> tuple[ShareLink, str]:
        """Returns the link and the token (shown once; only its hash is kept)."""
        perms = (perms or LinkPerms()).validate()
        now = self.clock()
        link = ShareLink(
            id=uuid.uuid4(), space_id=space_id, label=label, perms=perms,
            require_login=default_require_login(perms) if require_login is None
            else require_login,
            created_at=now, expires_at=check_expiry(now, now + ttl),
            allowed_emails=tuple(allowed_emails))
        token = new_link_token()
        self.links[link.id] = link
        self.by_hash[token_hash(token)] = link.id
        return link, token

    def rotate(self, link_id: uuid.UUID) -> str:
        """New token for the same link and guests; the old token stops at once (G1)."""
        for h, lid in list(self.by_hash.items()):
            if lid == link_id:
                del self.by_hash[h]
        token = new_link_token()
        self.by_hash[token_hash(token)] = link_id
        return token

    def guest_for(self, link: ShareLink, *, guest_id: uuid.UUID | None = None,
                  **kw: object) -> Principal:
        return guest_principal(space_id=link.space_id, link_id=link.id, guest_id=guest_id,
                               **kw)  # type: ignore[arg-type]

    # ---- SpaceService

    async def resolve_link(self, token: str) -> ShareLink:
        lid = self.by_hash.get(token_hash(token))
        link = self.links.get(lid) if lid else None
        if link is None or link.state(self.clock()) != "active":
            raise LinkGone()
        return link

    async def scope_for(self, principal: Principal) -> SpaceScope:
        self.scope_lookups += 1
        if not principal.is_guest:
            return SpaceScope.owner()
        link = self.links.get(principal.link_id) if principal.link_id else None
        space = self.spaces.get(principal.space_id) if principal.space_id else None
        if link is None or space is None:
            raise LinkGone()
        return build_scope(principal, space, self.items[space.id], link, self.clock())

    async def revoke(self, link_id: uuid.UUID, *, actor: str) -> RevokeReport:
        link = self.links[link_id]
        if link.revoked_at is None:
            self.links[link_id] = replace(link, revoked_at=self.clock())
        streams = self.registry.revoke(link_id)
        jobs = len(self.running_jobs.pop(link_id, []))
        drafts = len(self.pending_drafts.pop(link_id, []))
        return RevokeReport(link_id, streams, jobs, drafts)


class FakeThread:
    def __init__(self, clock: Callable[[], datetime] = _now) -> None:
        self.clock = clock
        self.messages: list[ThreadMessage] = []

    async def post(self, space_id: uuid.UUID, author: Author, text: str) -> ThreadMessage:
        m = ThreadMessage(uuid.uuid4(), space_id, author, text, parse_mentions(text),
                          task_state(text), self.clock())
        self.messages.append(m)
        return m

    async def read(self, space_id: uuid.UUID, since: datetime | None = None,
                   limit: int = 50) -> list[ThreadMessage]:
        out = [m for m in self.messages if m.space_id == space_id
               and (since is None or m.created_at > since)]
        return out[-limit:]


@dataclass
class _Prov:
    space_id: uuid.UUID
    principal_id: str
    first_commit: str
    last_commit: str
    cleared_at: datetime | None = None
    cleared_by: str | None = None


class FakeProvenanceStore:
    def __init__(self) -> None:
        self.rows: dict[str, _Prov] = {}

    async def mark(self, path: str, space_id: uuid.UUID, principal_id: str,
                   commit: str) -> None:
        row = self.rows.get(path)
        if row is None:
            self.rows[path] = _Prov(space_id, principal_id, commit, commit)
        else:  # a new guest write re-taints a cleared path
            row.principal_id, row.last_commit = principal_id, commit
            row.cleared_at = row.cleared_by = None

    async def lookup(self, paths: Sequence[str]) -> ProvenanceMap:
        return {p: Provenance("guest", r.principal_id) for p in paths
                if (r := self.rows.get(p)) is not None and r.cleared_at is None}

    async def clear(self, path: str, *, actor: str) -> bool:
        """Owner act in the panel only; an owner AI edit never calls this (G18)."""
        if actor != "owner":
            raise PermissionError("only the owner clears provenance")
        row = self.rows.get(path)
        if row is None or row.cleared_at is not None:
            return False
        row.cleared_at, row.cleared_by = _now(), actor
        return True


class FakeLoginMailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def send_code(self, to: str, subject: str, body: str) -> None:
        self.sent.append((to, subject, body))

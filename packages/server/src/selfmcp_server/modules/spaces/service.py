"""``Spaces``: the ``SpaceService`` (scope, link resolution, revoke) plus the owner-side
setup the panel's Share screen calls (ARCH §15A; ADR 0088).

Every guest call reads its scope from storage (``scope_for``): no cache, so a revoke or an
expiry takes effect on the next request (G22). Unknown, expired, revoked and archived links
all raise ``LinkGone`` (G3).
"""

from __future__ import annotations

import contextlib
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.auth import GUEST_PREFIX, Principal
from selfmcp_core.contracts.notes_git import protected
from selfmcp_core.contracts.spaces import (
    DEFAULT_LINK_TTL,
    GUEST_TOOLS,
    NEVER_FOR_GUESTS,
    NEVER_FOR_GUESTS_PREFIXES,
    SPACE_ITEM_KINDS,
    CatalogFacts,
    GuestDenied,
    LinkGone,
    LinkPerms,
    PermsError,
    RevokeReport,
    ShareLink,
    Space,
    SpaceItem,
    SpaceScope,
    build_scope,
    canonical_note_path,
    check_expiry,
    default_require_login,
    free_destination,
    is_builtin_upstream,
    is_link_token,
    new_link_token,
    normalize_email,
    safe_display_name,
    token_hash,
    under_prefix,
)
from selfmcp_server.modules.spaces.registry import KeyedLocks, LinkRegistry
from selfmcp_server.modules.spaces.repo import GuestInfo, SpaceRepo

log = logging.getLogger(__name__)

TITLE_MAX = 120
TEXT_MAX = 8000  # description, conventions, who is who
REF_MAX = 512
TOUCH_EVERY = timedelta(minutes=1)
_DOMAIN_RE = re.compile(r"^@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}$")


@dataclass(frozen=True)
class ToolInfo:
    """What the Share screen checks about a tool at grant time (the guest front re-checks
    ``facts`` on every call)."""

    facts: CatalogFacts
    secret_slots: tuple[str, ...] = ()
    free_destination: bool = False  # contracts.spaces.free_destination (G15)
    builtin: bool = False  # an owner/guest builtin row: never grantable (G27)


ToolLookup = Callable[[str], Awaitable[ToolInfo | None]]


def tool_info_from_entry(entry: Any, *, provider_kind: str | None = None) -> ToolInfo:
    """``contracts.catalog.CatalogEntry`` -> ``ToolInfo``. ``provider_kind`` is the
    upstream provider's ``kind`` when the caller can resolve it."""
    return ToolInfo(
        facts=CatalogFacts(def_hash=entry.def_hash, status=entry.status, effect=entry.effect,
                           sensitive_output=bool(entry.sensitive_output)),
        secret_slots=tuple(entry.secret_slots or ()),
        free_destination=free_destination(entry.input_schema),
        builtin=is_builtin_upstream(entry.upstream_id, provider_kind))


class SpacesError(Exception):
    """Owner-side refusal: ``code`` is ``not_found`` or ``invalid``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def guest_uuid(principal: Principal) -> uuid.UUID | None:
    try:
        return uuid.UUID(principal.principal_id.removeprefix(GUEST_PREFIX))
    except ValueError:
        return None


def tool_refused_reason(exposed_name: str) -> str | None:
    if exposed_name in GUEST_TOOLS:
        return f"{exposed_name} is part of every space: share notes, files or the thread instead"
    if exposed_name in NEVER_FOR_GUESTS or exposed_name.startswith(NEVER_FOR_GUESTS_PREFIXES):
        return f"{exposed_name} can never be shared with guests"
    return None


class Spaces:
    """``contracts.spaces.SpaceService`` + owner setup. ``tool_lookup`` reads the catalog;
    without it no tool or secret can be granted (fail closed)."""

    def __init__(self, repo: SpaceRepo, *, registry: LinkRegistry | None = None,
                 clock: Clock = system_clock, tool_lookup: ToolLookup | None = None) -> None:
        self.repo = repo
        self.registry = registry or LinkRegistry()
        self.clock = clock
        self.tool_lookup = tool_lookup
        self._draft_locks = KeyedLocks()

    # ------------------------------------------------------------ SpaceService
    async def resolve_link(self, token: str) -> ShareLink:
        if not isinstance(token, str) or not is_link_token(token):
            raise LinkGone()
        link = await self.repo.link_by_hash(token_hash(token))
        now = self.clock.now()
        if link is None or link.state(now) != "active":
            raise LinkGone()
        if await self.repo.get_space(link.space_id) is None:  # archived
            raise LinkGone()
        if link.last_used_at is None or now - link.last_used_at >= TOUCH_EVERY:
            await self.repo.touch_link(link.id, now)
        return link

    async def scope_for(self, principal: Principal) -> SpaceScope:
        if not principal.is_guest:
            return SpaceScope.owner()
        gid = guest_uuid(principal)
        if principal.link_id is None or principal.space_id is None or gid is None:
            raise LinkGone()
        rows = await self.repo.scope_rows(principal.link_id, gid)
        if rows is None:
            raise LinkGone()
        link, space, items = rows
        return build_scope(principal, space, items, link, self.clock.now())

    async def revoke(self, link_id: uuid.UUID, *, actor: str) -> RevokeReport:
        counts = await self.repo.revoke_link(link_id, self.clock.now(), actor)
        if counts is None:
            raise SpacesError("not_found", "no such link")
        streams = self.registry.revoke(link_id)
        log.info("share link revoked", extra={"fields": {
            "link_id": str(link_id), "actor": actor, "streams": streams,
            "drafts": counts.drafts_rejected, "jobs": counts.jobs_cancelled,
            "tokens": counts.tokens_revoked}})
        return RevokeReport(link_id, streams, counts.jobs_cancelled, counts.drafts_rejected)

    # ------------------------------------------------------------ guest helpers
    async def anonymous_guest_id(self, link_id: uuid.UUID) -> uuid.UUID:
        """The link's one anonymous guest (no login, G25); created on first use."""
        return await self.repo.anonymous_guest(link_id)

    async def guests(self, link_id: uuid.UUID) -> list[GuestInfo]:
        """Owner view: the link's guests (anonymous one and verified addresses)."""
        return await self.repo.list_guests(link_id)

    async def activity(self, space_id: uuid.UUID, *, limit: int = 50) -> list[Any]:
        """Owner view: the space's guest calls from the call log, newest first (G28)."""
        return list(await self.repo.activity(space_id, limit))

    async def guest_paths(self, space_id: uuid.UUID) -> list[str]:
        """Owner view: note paths still marked as guest content (G18)."""
        return await self.repo.guest_paths(space_id)

    async def guest_origin(self, principal_id: str) -> tuple[str | None, str, str] | None:
        """(verified display name or None, link label, space title) for a guest draft's
        approve page header (G16). Values are re-checked by ``guest_draft_header``."""
        try:
            gid = uuid.UUID(principal_id.removeprefix(GUEST_PREFIX))
        except ValueError:
            return None
        if not principal_id.startswith(GUEST_PREFIX):
            return None
        g = await self.repo.guest(gid)
        if g is None:
            return None
        link = await self.repo.get_link(g.link_id)
        if link is None:
            return None
        space = await self.repo.get_space(link.space_id)
        name = safe_display_name(g.display_name) if g.verified else None
        return name, link.label, space.title if space is not None else ""

    def draft_slot(self, scope: SpaceScope) -> AbstractAsyncContextManager[None]:
        """Hold around ``check_draft_budget`` + the call that creates the draft, so parallel
        guest calls of one link cannot all pass the check (one worker, ARCH §5.7)."""
        if scope.unrestricted or scope.link_id is None:
            return contextlib.nullcontext()
        return self._draft_locks.lock(scope.link_id)

    async def check_draft_budget(self, scope: SpaceScope) -> None:
        """Before a guest call becomes an owner draft (G16): ≤ N pending, ≤ M per day.
        Counted from the outbox rows of the link (``outbox.link_id``)."""
        if scope.unrestricted or scope.link_id is None:
            return
        now = self.clock.now()
        usage = await self.repo.draft_usage(scope.link_id, now - timedelta(days=1))
        q = scope.quota
        if usage.pending >= q.pending_drafts:
            raise GuestDenied("quota_exceeded", f"{q.pending_drafts} requests already wait "
                              "for the owner; try again after the owner decides")
        if usage.created_since >= q.drafts_per_day:
            raise GuestDenied("quota_exceeded", f"at most {q.drafts_per_day} requests per "
                              f"day; resets by {(now + timedelta(days=1)).isoformat()}")

    async def guest_readable_note(self, path: str) -> bool:
        """Is ``path`` inside a notes item of a space with an active link that shares
        notes? Case-folded (a wider match is the safe side). Owner writes there leave the
        server like a send while the connection is tainted (ADR 0091)."""
        try:
            p = canonical_note_path(path).casefold()
        except ValueError:
            return True
        now = self.clock.now()
        for space in await self.repo.list_spaces():
            links = [lk for lk in await self.repo.list_links(space.id)
                     if lk.state(now) == "active" and lk.perms.notes != "none"]
            if not links:
                continue
            for it in await self.repo.items(space.id):
                if it.kind == "notes" and under_prefix(p, it.ref.casefold()):
                    return True
        return False

    # ------------------------------------------------------------ owner: spaces
    async def create_space(self, title: str, *, description: str = "",
                           conventions: str = "", who_is_who: str = "") -> Space:
        space = Space(uuid.uuid4(), _title(title), _text(description, "description"),
                      _text(conventions, "conventions"), _text(who_is_who, "who_is_who"))
        await self.repo.insert_space(space)
        return space

    async def update_space(self, space_id: uuid.UUID, **fields: str) -> Space:
        space = await self._space(space_id)
        allowed = {"title", "description", "conventions", "who_is_who"}
        bad = set(fields) - allowed
        if bad:
            raise SpacesError("invalid", f"unknown fields: {sorted(bad)}")
        clean = {k: (_title(v) if k == "title" else _text(v, k)) for k, v in fields.items()}
        new = replace(space, **clean)  # type: ignore[arg-type]
        await self.repo.update_space(new)
        return new

    async def archive_space(self, space_id: uuid.UUID, *, actor: str) -> list[RevokeReport]:
        """Revoke every link, then hide the space. Its notes, files and thread stay."""
        await self._space(space_id)
        reports = [await self.revoke(lk.id, actor=actor)
                   for lk in await self.repo.list_links(space_id) if lk.revoked_at is None]
        await self.repo.archive_space(space_id, self.clock.now())
        return reports

    async def get_space(self, space_id: uuid.UUID) -> Space | None:
        return await self.repo.get_space(space_id)

    async def list_spaces(self) -> list[Space]:
        return await self.repo.list_spaces()

    async def items(self, space_id: uuid.UUID) -> list[SpaceItem]:
        return await self.repo.items(space_id)

    async def add_item(self, space_id: uuid.UUID, kind: str, ref: str) -> SpaceItem:
        await self._space(space_id)
        if kind == "chat":
            raise PermsError("chats cannot be shared with guests in alpha; they come with "
                             "federation (ARCH D10)")
        if kind not in SPACE_ITEM_KINDS:
            raise PermsError(f"unknown item kind: {kind!r}")
        if not isinstance(ref, str) or not ref.strip() or len(ref) > REF_MAX:
            raise PermsError("an item needs a reference")
        if kind == "notes":
            try:
                ref = canonical_note_path(ref)
            except ValueError as exc:
                raise PermsError(f"not a valid note path or folder: {ref!r}") from exc
            if protected(ref):
                raise PermsError(f"{ref} is protected and cannot be shared")
        elif kind == "tool":
            reason = tool_refused_reason(ref)
            if reason:
                raise PermsError(reason)
            info = await self._tool(ref)
            if info.builtin:
                raise PermsError(f"{ref} is a built-in tool of this server; it can never be "
                                 "shared with guests")
            if info.facts.sensitive_output:
                raise PermsError(f"{ref} reads messages or mail; such tools cannot be shared "
                                 "with guests in alpha (ARCH D10)")
        item = SpaceItem(space_id, kind, ref)  # type: ignore[arg-type]
        await self.repo.add_item(item)
        return item

    async def remove_item(self, space_id: uuid.UUID, kind: str, ref: str) -> bool:
        """Takes effect on the next guest call: scopes intersect grants with items."""
        if kind == "notes":
            try:
                ref = canonical_note_path(ref)
            except ValueError:
                return False
        return await self.repo.remove_item(SpaceItem(space_id, kind, ref))  # type: ignore[arg-type]

    # ------------------------------------------------------------ owner: links
    async def create_link(self, space_id: uuid.UUID, *, label: str,
                          perms: LinkPerms | None = None, require_login: bool | None = None,
                          expires_at: datetime | None = None, ttl: timedelta | None = None,
                          allowed_emails: Sequence[str] = (),
                          delegation_approval: str | None = None) -> tuple[ShareLink, str]:
        """Returns the link and its token, shown once (only the hash is stored).
        ``delegation_approval`` is the id of the fresh passkey approval the panel obtained
        when any tool grant is delegated (G17)."""
        await self._space(space_id)
        perms = await self._check_perms(space_id, (perms or LinkPerms()).validate(),
                                        delegation_approval)
        now = self.clock.now()
        if expires_at is None:
            expires_at = now + (ttl or DEFAULT_LINK_TTL)
        try:
            expires_at = check_expiry(now, expires_at)
        except ValueError as exc:
            raise PermsError(str(exc)) from exc
        emails = _allow_list(allowed_emails)
        login = default_require_login(perms) if require_login is None else bool(require_login)
        if emails and not login:
            raise PermsError("an address allow-list needs login")
        link = ShareLink(id=uuid.uuid4(), space_id=space_id, label=_label(label), perms=perms,
                         require_login=login, created_at=now, expires_at=expires_at,
                         allowed_emails=emails)
        token = new_link_token()
        await self.repo.insert_link(link, token_hash(token))
        log.info("share link created", extra={"fields": {
            "link_id": str(link.id), "space_id": str(space_id), "login": login,
            "beyond_read": perms.beyond_read}})
        return link, token

    async def list_links(self, space_id: uuid.UUID) -> list[ShareLink]:
        return await self.repo.list_links(space_id)

    async def get_link(self, link_id: uuid.UUID) -> ShareLink | None:
        return await self.repo.get_link(link_id)

    async def rotate(self, link_id: uuid.UUID) -> str:
        """New token for the same link and guests; the old one stops at once (G1) and the
        streams opened through it are closed. Guests who already signed in keep their
        session (same link, same guests): to cut a guest off, revoke the link."""
        await self._active_link(link_id)
        token = new_link_token()
        await self.repo.set_token_hash(link_id, token_hash(token), self.clock.now())
        self.registry.revoke(link_id)
        return token

    async def renew(self, link_id: uuid.UUID, expires_at: datetime) -> ShareLink:
        link = await self._active_link(link_id)
        try:
            expires_at = check_expiry(self.clock.now(), expires_at)
        except ValueError as exc:
            raise PermsError(str(exc)) from exc
        new = replace(link, expires_at=expires_at)
        await self.repo.update_link(new)
        return new

    async def set_require_login(self, link_id: uuid.UUID, on: bool) -> ShareLink:
        """Turning it off for a link beyond read is allowed (the panel warns, G4)."""
        link = await self._active_link(link_id)
        if not on and link.allowed_emails:
            raise PermsError("an address allow-list needs login")
        new = replace(link, require_login=bool(on))
        await self.repo.update_link(new)
        return new

    # ------------------------------------------------------------ internals
    async def _space(self, space_id: uuid.UUID) -> Space:
        space = await self.repo.get_space(space_id)
        if space is None:
            raise SpacesError("not_found", "no such space")
        return space

    async def _active_link(self, link_id: uuid.UUID) -> ShareLink:
        link = await self.repo.get_link(link_id)
        if link is None:
            raise SpacesError("not_found", "no such link")
        if link.state(self.clock.now()) == "revoked":
            raise SpacesError("invalid", "the link is revoked; create a new one")
        return link

    async def _tool(self, exposed_name: str) -> ToolInfo:
        if self.tool_lookup is None:
            raise PermsError("the tool catalog is unavailable; tools cannot be shared")
        info = await self.tool_lookup(exposed_name)
        if info is None:
            raise PermsError(f"unknown tool: {exposed_name}")
        return info

    async def _check_perms(self, space_id: uuid.UUID, perms: LinkPerms,
                           delegation_approval: str | None) -> LinkPerms:
        items = await self.repo.items(space_id)
        tool_items = {it.ref for it in items if it.kind == "tool"}
        secret_items = {it.ref for it in items if it.kind == "secret"}
        if perms.notes != "none" and not any(it.kind == "notes" for it in items):
            raise PermsError("the space has no notes to share")
        for g in perms.tools:
            if g.exposed_name not in tool_items:
                raise PermsError(f"{g.exposed_name} is not an item of this space")
            reason = tool_refused_reason(g.exposed_name)
            if reason:
                raise PermsError(reason)
            info = await self._tool(g.exposed_name)
            if info.builtin:
                raise PermsError(f"{g.exposed_name} is a built-in tool of this server; it can "
                                 "never be shared with guests")
            f = info.facts
            if f.status != "active":
                raise PermsError(f"{g.exposed_name} is {f.status}")
            if f.def_hash != g.def_hash:
                raise PermsError(f"{g.exposed_name} changed since it was shown; review it again")
            if f.sensitive_output:
                raise PermsError(f"{g.exposed_name} reads messages or mail; not shareable "
                                 "with guests in alpha (ARCH D10)")
            if g.delegated and not delegation_approval:
                raise PermsError(f"delegating {g.exposed_name} needs a fresh passkey approval")
        for s in perms.secrets:
            if s.item_id not in secret_items:
                raise PermsError(f"secret {s.item_id} is not an item of this space")
            info = await self._tool(s.exposed_name)
            if not info.secret_slots:
                raise PermsError(f"{s.exposed_name} declares no secret slot")
            if info.free_destination:
                raise PermsError(f"{s.exposed_name} lets the caller choose where it connects; "
                                 "it cannot carry a shared secret (G15)")
        return perms


def _title(title: str) -> str:
    if not isinstance(title, str) or not title.strip() or len(title) > TITLE_MAX:
        raise SpacesError("invalid", f"a title is 1-{TITLE_MAX} characters")
    if any(ord(c) < 32 for c in title):
        raise SpacesError("invalid", "the title has control characters")
    return title.strip()


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or len(value) > TEXT_MAX:
        raise SpacesError("invalid", f"{name} is at most {TEXT_MAX} characters")
    return value


def _label(label: str) -> str:
    safe = safe_display_name(label)
    if safe is None:
        raise PermsError("a link label is 1-40 letters, digits, spaces or ._- and cannot "
                         "use words like owner or admin")
    return safe


def _allow_list(entries: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in entries:
        e = str(raw).strip()
        if e.startswith("@"):
            if not _DOMAIN_RE.match(e) or ".." in e:
                raise PermsError(f"not a domain: {e!r}")
            e = e.lower()
        else:
            norm = normalize_email(e)
            if norm is None:
                raise PermsError(f"not an e-mail address: {e!r}")
            e = norm
        if e not in out:
            out.append(e)
    return tuple(out)

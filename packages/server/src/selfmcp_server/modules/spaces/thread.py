"""The shared thread of a space (ARCH §15A.4; G6, G18, G19, G26).

``RepoThread`` is the storage-level ``contracts.spaces.Thread``. ``ThreadService`` is what
tools call: the author comes only from the credential (``author_for``), guests are held to
their scope and per-link limits, and every reader gets guest text wrapped as untrusted.
Mentions and tasks are stored as display data and trigger nothing.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.spaces import (
    Author,
    GuestDenied,
    LinkQuota,
    SpaceService,
    ThreadMessage,
    author_for,
    check_thread_text,
    parse_mentions,
    task_state,
)
from selfmcp_server.modules.spaces.registry import KeyedLocks
from selfmcp_server.modules.spaces.repo import SpaceRepo

READ_LIMIT_MAX = 200
OWNER_QUOTA = LinkQuota()  # message size for owner posts; owners have no hourly limit


class RepoThread:
    """``contracts.spaces.Thread`` over a ``SpaceRepo``."""

    def __init__(self, repo: SpaceRepo, clock: Clock = system_clock) -> None:
        self.repo = repo
        self.clock = clock

    async def post(self, space_id: uuid.UUID, author: Author, text: str, *,
                   link_id: uuid.UUID | None = None,
                   call_id: str | None = None) -> ThreadMessage:
        msg = ThreadMessage(uuid.uuid4(), space_id, author, text, parse_mentions(text),
                            task_state(text), self.clock.now())
        await self.repo.insert_message(msg, link_id=link_id, call_id=call_id)
        return msg

    async def read(self, space_id: uuid.UUID, since: datetime | None = None,
                   limit: int = 50) -> list[ThreadMessage]:
        return await self.repo.messages(space_id, since,
                                        max(0, min(int(limit), READ_LIMIT_MAX)))


class ThreadService:
    def __init__(self, thread: RepoThread, spaces: SpaceService, repo: SpaceRepo,
                 clock: Clock = system_clock) -> None:
        self.thread = thread
        self.spaces = spaces
        self.repo = repo
        self.clock = clock
        self._post_locks = KeyedLocks()

    async def _space_for(self, principal: Principal, space_id: uuid.UUID | None,
                         op: str) -> tuple[uuid.UUID, LinkQuota, uuid.UUID | None]:
        scope = await self.spaces.scope_for(principal)  # LinkGone for a dead link
        if scope.unrestricted:
            if space_id is None:
                raise GuestDenied("invalid_argument", "which space? (spaces_list)")
            if await self.repo.get_space(space_id) is None:
                raise GuestDenied("not_found", "no such space")
            return space_id, OWNER_QUOTA, None
        if not scope.thread_allowed(op):  # type: ignore[arg-type]
            raise GuestDenied("permission_denied", f"this link does not allow thread {op}")
        assert scope.space_id is not None
        if space_id is not None and space_id != scope.space_id:
            raise GuestDenied("not_found", "no such space")
        return scope.space_id, scope.quota, scope.link_id

    async def post_as(self, principal: Principal, text: str, *,
                      space_id: uuid.UUID | None = None, display_name: str | None = None,
                      via_panel: bool = False, call_id: str | None = None) -> ThreadMessage:
        """``display_name`` is the verified guest's stored name (WS-Auth), never request
        text; without it a guest is shown as ``guest``."""
        sid, quota, link_id = await self._space_for(principal, space_id, "post")
        text = check_thread_text(text, quota)
        author = author_for(principal, display_name=display_name, via_panel=via_panel)
        if not principal.is_guest:
            return await self.thread.post(sid, author, text, link_id=link_id, call_id=call_id)
        async with self._post_locks.lock(author.id):  # count + insert as one step
            now = self.clock.now()
            if await self.repo.count_posts(author.id, now - timedelta(hours=1)) \
                    >= quota.thread_posts_per_hour:
                raise GuestDenied("quota_exceeded", f"at most {quota.thread_posts_per_hour} "
                                  f"posts per hour; resets by "
                                  f"{(now + timedelta(hours=1)).isoformat()}")
            return await self.thread.post(sid, author, text, link_id=link_id,
                                          call_id=call_id)

    async def read_as(self, principal: Principal, *, space_id: uuid.UUID | None = None,
                      since: datetime | None = None, limit: int = 50) -> dict[str, Any]:
        """Messages for any reader; guest messages are wrapped (quoted, author, provenance,
        notice). ``untrusted`` tells the caller to taint the reading connection."""
        sid, _, _ = await self._space_for(principal, space_id, "read")
        msgs = await self.thread.read(sid, since, limit)
        return {"space_id": str(sid),
                "messages": [m.for_owner() for m in msgs],
                "untrusted": any(m.author.kind == "guest" for m in msgs)}

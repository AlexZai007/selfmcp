"""New messages -> ``message.received`` events, and the search cache (ARCH §4.9, §4.15).

The adapter hands every new message (missed ones first, after a restart) to
``on_message``. Messages of opted-in chats go to the cache; incoming ones in scope are
queued and emitted at ``EMIT_RATE`` per second, half the per-instance cap of 20/s. The
update counters are written to the volume only when the queue is empty and no event is
being sent, so a crash or a stop repeats events instead of losing them (a queue that
overflows drops the newest ones and counts them in ``dropped``). Events are notifications, not a
copy of the chat: a message is always readable through ``history``/``search``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from selfmcp_connector_sdk import bridge, log
from selfmcp_tg.adapter import Message
from selfmcp_tg.deny import DenyList
from selfmcp_tg.state import MessageCache

EVENT_TYPE = "message.received"
EMIT_RATE = 10.0
EMIT_RETRIES = 3
EMIT_BACKOFF_S = 1.0
EMIT_STUCK_S = 5.0
QUEUE_MAX = 1000
PREVIEW_CHARS = 280
_SCOPES = {"private": {"private", "bot"}, "groups": {"private", "bot", "group"},
           "all": {"private", "bot", "group", "channel"}}
Emitter = Callable[[str, Mapping[str, Any]], Awaitable[None]]
logger = log.get_logger("telegram.watcher")


@dataclass
class Status:
    state: str = "starting"  # starting | ok | auth_required | degraded | error
    reason: str = ""
    emitted: int = 0
    emit_failed: int = 0
    dropped: int = 0
    cached: int = 0
    last_event: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.state, "reason": self.reason, "emitted": self.emitted,
                "emit_failed": self.emit_failed, "dropped": self.dropped,
                "cached": self.cached, "last_event": self.last_event}


def event_data(m: Message) -> dict[str, Any]:
    preview = m.text or (f"[{m.media.kind}]" if m.media is not None else "")
    return {"chat": m.chat_title[:200], "chat_id": str(m.chat_id), "message_id": m.id,
            "from": m.sender_name[:200], "preview": preview[:PREVIEW_CHARS]}


class EventPump:
    def __init__(self, *, deny: DenyList, scope: str, status: Status,
                 cache: MessageCache | None = None, emit: Emitter | None = None,
                 save_state: Callable[[], None] | None = None) -> None:
        self.deny = deny
        self.kinds = _SCOPES[scope]
        self.status = status
        self.cache = cache
        self.cached_ids: set[int] = set()
        self.emit: Emitter = emit or bridge.aemit
        self.save_state = save_state or (lambda: None)
        self.queue: asyncio.Queue[Message] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.emit_interval_s = 1.0 / EMIT_RATE
        self.emit_backoff_s = EMIT_BACKOFF_S
        self.stuck_s = EMIT_STUCK_S
        self._dirty = False
        self._busy = False  # an event is being emitted

    async def on_message(self, m: Message) -> None:
        self._dirty = True
        if self.deny.hides(m):
            return  # the notification bot's chat: no event, no cache (deny_values)
        if self.cache is not None and m.chat_id in self.cached_ids:
            self.status.cached += self.cache.add([m])
        if m.outgoing or m.chat_kind not in self.kinds:
            return
        try:
            self.queue.put_nowait(m)
        except asyncio.QueueFull:
            self.status.dropped += 1

    async def _emit(self, data: dict[str, Any]) -> str:
        """``sent``, ``dropped`` (core could never take it) or ``refused`` (try later)."""
        for attempt in range(EMIT_RETRIES + 1):
            try:
                await self.emit(EVENT_TYPE, data)
                return "sent"
            except ValueError:
                self.status.emit_failed += 1
                return "dropped"
            except bridge.BridgeError:
                if attempt < EMIT_RETRIES:
                    await asyncio.sleep(self.emit_backoff_s * 2 ** attempt)
        self.status.emit_failed += 1
        return "refused"

    def _maybe_save(self) -> None:
        """Write the counters only when nothing waits: saved counters never pass an event
        that was not handed to core, so a crash or a stop repeats events, never loses them."""
        if not self._dirty or self._busy or not self.queue.empty():
            return
        try:
            self.save_state()
        except OSError as exc:
            logger.warning("state not saved: %s", type(exc).__name__)
            return
        self._dirty = False

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._maybe_save()
            try:
                m = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            self._busy = True
            while (res := await self._emit(event_data(m))) == "refused":
                if self.status.state == "ok":
                    self.status.state, self.status.reason = "degraded", "events are refused"
                if stop.is_set():
                    return
                await asyncio.sleep(self.stuck_s)
            self._busy = False
            if self.status.reason == "events are refused":
                self.status.state, self.status.reason = "ok", ""
            if res == "sent":
                self.status.emitted += 1
                self.status.last_event = time.time()
            await asyncio.sleep(self.emit_interval_s)

    def flush(self) -> None:
        """Called on stop: counters are written only if every queued event went out."""
        self._maybe_save()

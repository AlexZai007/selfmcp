"""Service-mode poller: new mail in the watched mailbox -> ``mail.received`` events.

State (UIDVALIDITY + last seen UID per mailbox) lives in the instance volume; it holds no
secrets and no message content. The first poll only records a baseline, so connecting a
full mailbox emits nothing; a UIDVALIDITY change re-baselines the same way. At most
``MAX_PER_POLL`` events are emitted per poll (newest first); core caps storage anyway.
Emits are paced at ``EMIT_RATE`` per second, half the per-instance cap of 20/s (ARCH §4.9,
ADR 0020 #23). A refused emit (bridge or rate limit) is retried with backoff; if it still
fails, the last seen UID stops before that message, so the rest is emitted next poll.
Events are notifications, not a copy of the mailbox: a message is always readable through
``search``/``read``. The polling loop never ends on an error, only when ``stop`` is set.
"""

from __future__ import annotations

import asyncio
import json
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aioimaplib

from selfmcp_connector_sdk import bridge, log
from selfmcp_mail import imap, message
from selfmcp_mail.settings import Settings

EVENT_TYPE = "mail.received"
MAX_PER_POLL = 50
PREVIEW_BYTES = 16 * 1024
EMIT_RATE = 10.0  # per second; core and the bridge cap at 20/s per instance
EMIT_RETRIES = 3
EMIT_BACKOFF_S = 1.0
Emitter = Callable[[str, Mapping[str, Any]], Awaitable[None]]
logger = log.get_logger("mail.watcher")


@dataclass
class Status:
    state: str = "starting"  # starting | ok | auth_required | degraded
    reason: str = ""
    last_poll: float | None = None
    emitted: int = 0
    emit_failed: int = 0
    polls: int = 0
    consecutive_errors: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.state, "reason": self.reason, "last_poll": self.last_poll,
                "emitted": self.emitted, "emit_failed": self.emit_failed,
                "polls": self.polls}


class StateFile:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        tmp.replace(self.path)


def event_data(mailbox: str, uid: int, headers: Mapping[str, str], preview: str) -> dict[str, Any]:
    return {"mailbox": mailbox[:200], "uid": uid, "from": headers.get("from", "")[:200],
            "subject": headers.get("subject", "")[:200], "preview": preview[:280]}


class Watcher:
    def __init__(self, settings: Settings, *, emit: Emitter | None = None,
                 ssl_context: ssl.SSLContext | None = None,
                 env: dict[str, str] | None = None) -> None:
        self.s = settings
        self.emit: Emitter = emit or bridge.aemit
        self.ssl_context = ssl_context
        self.env = env
        self.state = StateFile(settings.state_dir / "mail-state.json")
        self.status = Status()
        self.emit_interval_s = 1.0 / EMIT_RATE
        self.emit_backoff_s = EMIT_BACKOFF_S

    async def _emit(self, data: dict[str, Any]) -> bool:
        """One event, retried with backoff on a bridge refusal (e.g. the rate limit).
        Returns False when it was still refused; an event core cannot take (ValueError:
        too large or malformed) is dropped and counted, never retried."""
        for attempt in range(EMIT_RETRIES + 1):
            try:
                await self.emit(EVENT_TYPE, data)
                return True
            except ValueError:
                self.status.emit_failed += 1
                return True  # permanent: move past this message
            except bridge.BridgeError:
                if attempt == EMIT_RETRIES:
                    break
                await asyncio.sleep(self.emit_backoff_s * 2 ** attempt)
        self.status.emit_failed += 1
        return False

    async def poll_once(self) -> int:
        mailbox = self.s.mailbox
        async with imap.connect(self.s, ssl_context=self.ssl_context, env=self.env) as sess:
            await sess.select(mailbox)
            data = self.state.load()
            entry = data.get(mailbox) if isinstance(data.get(mailbox), dict) else None
            if entry is None or entry.get("uidvalidity") != sess.uidvalidity:
                uids = await sess.uid_search(["ALL"])
                data[mailbox] = {"uidvalidity": sess.uidvalidity,
                                 "last_uid": max(uids, default=0)}
                self.state.save(data)
                return 0
            last = int(entry.get("last_uid", 0))
            uids = [u for u in await sess.uid_search(["UID", f"{last + 1}:*"]) if u > last]
            if not uids:
                return 0
            newest = sorted(uids)[-MAX_PER_POLL:]
            items = await sess.uid_fetch(
                newest, f"(UID BODY.PEEK[]<0.{PREVIEW_BYTES}>)")
            sent = 0
            done_to = max(uids)  # older than the newest MAX_PER_POLL: skipped on purpose
            got = sorted((i.uid, i.literal) for i in items if i.uid is not None)
            for n, (uid, literal) in enumerate(got):
                if n:
                    await asyncio.sleep(self.emit_interval_s)
                try:
                    headers = message.headers_summary(literal)
                except Exception:  # malformed headers: an event without them
                    headers = {}
                try:
                    preview = message.snippet(literal)
                except Exception:  # a truncated or odd message: no preview
                    preview = ""
                if not await self._emit(event_data(mailbox, uid, headers, preview)):
                    # keep this and later messages for the next poll
                    done_to = max((u for u in uids if u < uid), default=last)
                    break
                sent += 1
            data[mailbox] = {"uidvalidity": sess.uidvalidity, "last_uid": done_to}
            self.state.save(data)
            self.status.emitted += sent
            return sent

    async def run(self, *, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        while not stop.is_set():
            delay = float(self.s.poll_interval_s)
            try:
                await self.poll_once()
                self.status.state, self.status.reason = "ok", ""
                self.status.consecutive_errors = 0
            except imap.AuthFailed as exc:
                self.status.state, self.status.reason = "auth_required", str(exc)
                delay = max(delay, 300.0)
            except (imap.ImapError, OSError, TimeoutError, ssl.SSLError, ValueError,
                    aioimaplib.AioImapException) as exc:
                delay = self._degraded(delay, str(exc)[:200] or type(exc).__name__)
            except Exception as exc:  # never let the loop die while not stopped
                logger.warning("poll failed: %s", type(exc).__name__)
                delay = self._degraded(delay, f"unexpected error: {type(exc).__name__}")
            self.status.polls += 1
            self.status.last_poll = time.time()
            logger.info("poll %s: %s", self.status.polls, self.status.state)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), delay)

    def _degraded(self, delay: float, reason: str) -> float:
        self.status.consecutive_errors += 1
        self.status.state, self.status.reason = "degraded", reason
        return min(delay * 2.0 ** min(self.status.consecutive_errors, 4), 1800.0)

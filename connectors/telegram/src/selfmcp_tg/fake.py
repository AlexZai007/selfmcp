"""In-memory Telegram for tests: a fake MTProto adapter over a scripted world.

No network and no real account. Fixed values, like the ``multi-step-login`` fixture:

- phone: any ``+1555`` number; ``+15550000000`` answers a flood wait
- login code: ``24680``; cloud password (only when the world has one): ``fixture-cloud-pass``
- sessions look like ``fxtg_<token>``

The world keeps a ``pts`` counter per incoming message, so an adapter that starts with an
older ``state`` gets the missed messages first (catch-up), as with real Telegram updates.
``python -m selfmcp_tg --adapter fake --fake-data world.json`` runs the connector on a
world loaded from JSON; lines appended to ``world.json.inbox`` arrive as new messages.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from selfmcp_tg import adapter as A
from selfmcp_tg import net

CODE = "24680"
PASSWORD = "fixture-cloud-pass"  # noqa: S105 - fixture value, not a secret
PHONE_PREFIX = "+1555"
FLOOD_PHONE = "+15550000000"
FLOOD_WAIT_S = 30
SESSION_PREFIX = "fxtg_"
DC_ADDRESS = net.BOT_API_ADDRS[0]  # any address inside the published ranges


@dataclass
class FakeWorld:
    account: A.Account = field(default_factory=lambda: A.Account(
        id=1000, name="Fixture Owner", username="fixture_owner", phone="+15550100001"))
    password: str | None = None  # set to PASSWORD for an account with two-step verification
    chats: dict[int, A.Chat] = field(default_factory=dict)
    messages: dict[int, list[A.Message]] = field(default_factory=dict)
    blobs: dict[tuple[int, int], bytes] = field(default_factory=dict)
    pts: int = 0
    log: list[tuple[int, A.Message]] = field(default_factory=list)  # incoming, by pts
    sessions: set[str] = field(default_factory=set)
    any_session: bool = False  # file-driven worlds accept every fxtg_ session
    flood_next: int | None = None  # the next data call raises FloodWait(n)
    dc_address: str = DC_ADDRESS
    code_expired: bool = False
    live: list[FakeAdapter] = field(default_factory=list)
    max_live: int = 0
    calls: list[str] = field(default_factory=list)
    now: float | None = None

    # ---- building a world
    def add_chat(self, id: int, title: str, kind: str = "private", username: str = "") -> A.Chat:
        chat = A.Chat(id=id, title=title, kind=kind, username=username)
        self.chats[id] = chat
        self.messages.setdefault(id, [])
        return chat

    def _next_id(self, chat_id: int) -> int:
        return max((m.id for m in self.messages.get(chat_id, [])), default=0) + 1

    def add_message(self, chat_id: int, text: str, *, sender_id: int | None = None,
                    sender_name: str = "", outgoing: bool = False, date: int | None = None,
                    media: A.Media | None = None, blob: bytes = b"",
                    reply_to: int | None = None) -> A.Message:
        chat = self.chats[chat_id]
        if sender_id is None:
            sender_id = self.account.id if outgoing else (chat_id if chat_id > 0 else 2000)
        if not sender_name:
            sender_name = self.account.name if outgoing else chat.title
        msg = A.Message(id=self._next_id(chat_id), chat_id=chat_id, chat_title=chat.title,
                        sender_id=sender_id, sender_name=sender_name, text=text,
                        date=int(date if date is not None else (self.now or time.time())),
                        outgoing=outgoing, chat_kind=chat.kind, reply_to=reply_to, media=media)
        self.messages[chat_id].append(msg)
        if media is not None:
            self.blobs[(chat_id, msg.id)] = blob
        return msg

    async def incoming(self, chat_id: int, text: str, **kw: Any) -> A.Message:
        """A new message arrives: counted in ``pts`` and pushed to connected adapters."""
        msg = self.add_message(chat_id, text, **kw)
        self.pts += 1
        self.log.append((self.pts, msg))
        chat = self.chats[chat_id]
        self.chats[chat_id] = replace(chat, unread=chat.unread + (0 if msg.outgoing else 1))
        for ad in list(self.live):
            await ad._deliver(self.pts, msg)
        return msg

    def session_ok(self, session: str) -> bool:
        return session in self.sessions or (
            self.any_session and session.startswith(SESSION_PREFIX))

    @classmethod
    def from_file(cls, path: Path) -> FakeWorld:
        raw = json.loads(path.read_text())
        world = cls(any_session=True)
        if isinstance(raw.get("account"), dict):
            world.account = A.Account(**raw["account"])
        if raw.get("password"):
            world.password = str(raw["password"])
        for c in raw.get("chats") or []:
            world.add_chat(int(c["id"]), str(c["title"]), str(c.get("kind", "private")),
                           str(c.get("username", "")))
        for m in raw.get("messages") or []:
            world.add_message(int(m["chat_id"]), str(m["text"]),
                              outgoing=bool(m.get("outgoing", False)),
                              sender_id=m.get("sender_id"),
                              sender_name=str(m.get("sender_name", "")), date=m.get("date"))
        return world

    async def follow_inbox(self, path: Path, *, interval_s: float = 0.2) -> None:
        """Deliver each JSON line appended to ``path`` as an incoming message."""
        pos = 0
        while True:
            with suppress(OSError), path.open() as fh:
                fh.seek(pos)
                while line := fh.readline():
                    if not line.endswith("\n"):
                        break  # half-written line: read it next time
                    pos = fh.tell()
                    with suppress(ValueError, KeyError, TypeError):
                        m = json.loads(line)
                        await self.incoming(
                            int(m["chat_id"]), str(m["text"]),
                            sender_id=m.get("sender_id"),
                            sender_name=str(m.get("sender_name", "")))
            await asyncio.sleep(interval_s)


class FakeAdapter:
    def __init__(self, world: FakeWorld, session: str = "") -> None:
        self.world = world
        self.session = session
        self.connected = False
        self._code_sent_to: str | None = None
        self._code_ok = False
        self._handler: A.MessageHandler | None = None
        self._pts = 0
        self.delivered: list[int] = []  # pts values handed to the handler

    # ---- connection and login
    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False
        self._handler = None
        if self in self.world.live:
            self.world.live.remove(self)

    async def is_authorized(self) -> bool:
        return bool(self.session) and self.world.session_ok(self.session)

    async def send_code(self, phone: str) -> None:
        self.world.calls.append("send_code")
        if phone == FLOOD_PHONE:
            raise A.FloodWait(FLOOD_WAIT_S)
        if not phone.startswith(PHONE_PREFIX):
            raise A.PhoneInvalid("Telegram does not know this phone number")
        self._code_sent_to = phone
        self._code_ok = False

    def _login(self) -> A.Account:
        self.session = SESSION_PREFIX + secrets.token_urlsafe(24)
        self.world.sessions.add(self.session)
        return self.world.account

    async def sign_in_code(self, phone: str, code: str) -> A.Account:
        if self._code_sent_to != phone:
            raise A.CodeExpired("ask for a new code")
        if self.world.code_expired:
            self._code_sent_to = None
            raise A.CodeExpired("the code expired")
        if code != CODE:
            raise A.CodeInvalid("wrong code")
        self._code_ok = True
        if self.world.password is not None:
            raise A.PasswordNeeded("two-step verification is on")
        return self._login()

    async def sign_in_password(self, password: str) -> A.Account:
        if not self._code_ok:
            raise A.CodeExpired("ask for a new code")
        if password != self.world.password:
            raise A.PasswordInvalid("wrong password")
        return self._login()

    def export_session(self) -> str:
        return self.session

    async def me(self) -> A.Account:
        await self._need()
        return self.world.account

    def dc_address(self) -> str | None:
        return self.world.dc_address if self.connected else None

    async def _need(self, call: str = "") -> None:
        if not self.connected or not await self.is_authorized():
            raise A.NotAuthorized("the Telegram session is not valid any more")
        if call:
            self.world.calls.append(call)
            if self.world.flood_next is not None:
                wait, self.world.flood_next = self.world.flood_next, None
                raise A.FloodWait(wait)

    # ---- updates
    async def start_updates(self, state: Mapping[str, Any] | None,
                            handler: A.MessageHandler) -> None:
        await self._need()
        self._handler = handler
        self.world.live.append(self)
        self.world.max_live = max(self.world.max_live, len(self.world.live))
        since = state.get("pts") if isinstance(state, Mapping) else None
        if not isinstance(since, int) or since > self.world.pts:
            self._pts = self.world.pts  # first start: baseline, no backlog
            return
        self._pts = since
        for pts, msg in [e for e in self.world.log if e[0] > since]:
            await self._deliver(pts, msg)

    async def _deliver(self, pts: int, msg: A.Message) -> None:
        if self._handler is None or pts <= self._pts:
            return
        await self._handler(msg)
        self._pts = pts
        self.delivered.append(pts)

    def export_state(self) -> dict[str, Any]:
        return {"pts": self._pts}

    # ---- data
    async def chats(self, *, limit: int, query: str = "") -> list[A.Chat]:
        await self._need("chats")
        q = query.casefold()
        rows = [c for c in self.world.chats.values()
                if not q or q in c.title.casefold() or q in c.username.casefold()]
        rows.sort(key=lambda c: -max((m.date for m in self.world.messages[c.id]), default=0))
        return rows[:limit]

    async def resolve(self, ref: str) -> A.Chat:
        await self._need("resolve")
        ref = ref.strip()
        if ref.lstrip("-").isdigit() and int(ref) in self.world.chats:
            return self.world.chats[int(ref)]
        name = ref.removeprefix("https://t.me/").removeprefix("t.me/").removeprefix("@")
        for c in self.world.chats.values():
            if c.username and c.username.casefold() == name.casefold():
                return c
        raise A.NotFound(f"no chat {ref!r}")

    def _chat(self, chat_id: int) -> list[A.Message]:
        if chat_id not in self.world.messages:
            raise A.NotFound(f"no chat {chat_id}")
        return self.world.messages[chat_id]

    async def history(self, chat_id: int, *, limit: int, before_id: int = 0) -> list[A.Message]:
        await self._need("history")
        rows = [m for m in self._chat(chat_id) if not before_id or m.id < before_id]
        return sorted(rows, key=lambda m: -m.id)[:limit]

    async def search(self, query: str, *, chat_id: int | None, limit: int) -> list[A.Message]:
        await self._need("search")
        q = query.casefold()
        pools = [self._chat(chat_id)] if chat_id is not None else self.world.messages.values()
        rows = [m for pool in pools for m in pool if q in m.text.casefold()]
        return sorted(rows, key=lambda m: (-m.date, -m.id))[:limit]

    async def get_message(self, chat_id: int, message_id: int) -> A.Message:
        await self._need("get_message")
        for m in self._chat(chat_id):
            if m.id == message_id:
                return m
        raise A.NotFound(f"no message {message_id} in chat {chat_id}")

    async def download(self, chat_id: int, message_id: int, *,
                       max_bytes: int) -> tuple[A.Media, bytes]:
        msg = await self.get_message(chat_id, message_id)
        if msg.media is None:
            raise A.NotFound("this message has no file")
        if msg.media.size > max_bytes:
            raise A.AdapterError(f"the file is larger than {max_bytes} bytes")
        return msg.media, self.world.blobs[(chat_id, message_id)]

    async def send(self, chat_id: int, text: str, *, reply_to: int | None = None) -> A.Message:
        await self._need("send")
        self._chat(chat_id)
        return self.world.add_message(chat_id, text, outgoing=True, reply_to=reply_to)

    async def forward(self, from_chat_id: int, message_ids: list[int],
                      to_chat_id: int) -> list[A.Message]:
        await self._need("forward")
        self._chat(to_chat_id)
        out = []
        for mid in message_ids:
            src = await self.get_message(from_chat_id, mid)
            out.append(self.world.add_message(to_chat_id, src.text, outgoing=True,
                                              media=src.media,
                                              blob=self.world.blobs.get((from_chat_id, mid), b"")))
        return out


def factory(world: FakeWorld) -> A.AdapterFactory:
    return lambda session: FakeAdapter(world, session)

"""The only surface the connector uses to talk to Telegram (ARCH §4.15).

``TelethonAdapter`` implements it over MTProto; ``FakeAdapter`` implements it in memory
for tests. Everything above this module (setup, tools, events, cache, denials) is the same
code for both, so the offline tests exercise the real connector logic.

Ids are Telegram "marked" peer ids (users positive, groups and channels negative), the
same numbers a tool caller passes as ``chat``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Protocol

ChatKind = str  # "private" | "bot" | "group" | "channel"


class AdapterError(Exception):
    """A Telegram-side failure with a message that is safe to show."""


class NotAuthorized(AdapterError):
    pass


class FloodWait(AdapterError):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"Telegram asks to wait {seconds} s before trying again")
        self.seconds = max(1, int(seconds))


class PhoneInvalid(AdapterError):
    pass


class CodeInvalid(AdapterError):
    pass


class CodeExpired(AdapterError):
    pass


class PasswordNeeded(AdapterError):
    pass


class PasswordInvalid(AdapterError):
    pass


class NotFound(AdapterError):
    pass


@dataclass(frozen=True)
class Account:
    id: int
    name: str
    username: str = ""
    phone: str = ""

    @property
    def label(self) -> str:
        if self.username:
            return "@" + self.username
        if self.phone:
            p = self.phone if self.phone.startswith("+") else "+" + self.phone
            return p[:2] + "*" * max(0, len(p) - 6) + p[-4:]
        return self.name or str(self.id)


@dataclass(frozen=True)
class Chat:
    id: int
    title: str
    kind: ChatKind = "private"
    username: str = ""
    unread: int = 0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Media:
    kind: str  # photo | document | voice | video | other
    name: str = ""
    mime: str = "application/octet-stream"
    size: int = 0


@dataclass(frozen=True)
class Message:
    id: int
    chat_id: int
    chat_title: str
    sender_id: int
    sender_name: str
    text: str
    date: int  # unix seconds
    outgoing: bool = False
    chat_kind: ChatKind = "private"
    reply_to: int | None = None
    media: Media | None = None

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id, "chat_id": self.chat_id, "chat": self.chat_title,
            "from_id": self.sender_id, "from": self.sender_name, "text": self.text,
            "date": self.date, "outgoing": self.outgoing}
        if self.reply_to is not None:
            d["reply_to"] = self.reply_to
        if self.media is not None:
            d["media"] = asdict(self.media)
        return d


MessageHandler = Callable[[Message], Awaitable[None]]


class TelegramAdapter(Protocol):
    """One Telegram user session. ``state`` values are opaque JSON objects that hold
    update counters only (no keys, no content); the connector keeps them in its volume."""

    # -- connection and login
    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def is_authorized(self) -> bool: ...
    async def send_code(self, phone: str) -> None: ...
    async def sign_in_code(self, phone: str, code: str) -> Account: ...
    async def sign_in_password(self, password: str) -> Account: ...
    def export_session(self) -> str: ...
    async def me(self) -> Account: ...
    def dc_address(self) -> str | None: ...

    # -- updates: missed messages since ``state`` first (catch-up), then live ones
    async def start_updates(self, state: Mapping[str, Any] | None,
                            handler: MessageHandler) -> None: ...
    def export_state(self) -> dict[str, Any]: ...

    # -- data
    async def chats(self, *, limit: int, query: str = "") -> list[Chat]: ...
    async def resolve(self, ref: str) -> Chat: ...
    async def history(self, chat_id: int, *, limit: int,
                      before_id: int = 0) -> list[Message]: ...
    async def search(self, query: str, *, chat_id: int | None,
                     limit: int) -> list[Message]: ...
    async def get_message(self, chat_id: int, message_id: int) -> Message: ...
    async def download(self, chat_id: int, message_id: int, *,
                       max_bytes: int) -> tuple[Media, bytes]: ...
    async def send(self, chat_id: int, text: str, *,
                   reply_to: int | None = None) -> Message: ...
    async def forward(self, from_chat_id: int, message_ids: list[int],
                      to_chat_id: int) -> list[Message]: ...


AdapterFactory = Callable[[str], TelegramAdapter]
"""Builds an adapter from a session string ("" = not logged in yet)."""

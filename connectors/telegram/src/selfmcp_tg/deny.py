"""Connector-enforced denials (ARCH §4.10 ``deny_values``, §7.2).

The optional notification bot carries approval links to the owner. The user-account tools
must never reach that chat: not read it, not write to it, not see it in a list, a search,
a forward or an event. The bot's user id is the number in front of the bot token, so the
denial needs no network and holds from the first call.
"""

from __future__ import annotations

from collections.abc import Iterable

from selfmcp_tg.adapter import Chat, Message


class Denied(Exception):
    """Raised for an argument that names a denied chat. The text never says why."""

    def __init__(self) -> None:
        super().__init__("this chat is not available through SelfMCP tools")


def bot_id_of(token: str) -> int | None:
    head, sep, tail = token.partition(":")
    return int(head) if sep and tail and head.isdigit() else None


class DenyList:
    def __init__(self, ids: Iterable[int] = ()) -> None:
        self.ids = frozenset(ids)

    def __bool__(self) -> bool:
        return bool(self.ids)

    def check_chat(self, chat_id: int) -> None:
        if chat_id in self.ids:
            raise Denied

    def hides(self, m: Message) -> bool:
        return m.chat_id in self.ids or m.sender_id in self.ids

    def messages(self, rows: Iterable[Message]) -> list[Message]:
        return [m for m in rows if not self.hides(m)]

    def chats(self, rows: Iterable[Chat]) -> list[Chat]:
        return [c for c in rows if c.id not in self.ids]

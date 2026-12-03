"""``TelegramAdapter`` over Telethon (MTProto). The only module that imports Telethon.

The session is a ``StringSession`` handed in from the vault slot and never written to
disk. Update counters (``pts``/``qts``/``date``/``seq`` and per-channel ``pts`` with the
channel access hash, which is useless without the auth key) are exported for the volume
and loaded back into Telethon's message box, which then fetches the difference (catch-up).

Offline tests cover construction, state round trip and error mapping; the network paths
are checked against a real account in M4 (PLAN B5).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import functools
from collections.abc import Callable, Coroutine, Mapping
from typing import Any

# Telethon ships no type information and is absent from the root environment (it lives in
# this connector's own lock), so both mypy complaints are silenced on these lines only.
from telethon import (  # type: ignore[import-not-found,import-untyped,unused-ignore]
    TelegramClient,
    errors,
    events,
    utils,
)
from telethon import (  # type: ignore[import-not-found,import-untyped,unused-ignore]
    types as tl,
)
from telethon._updates.session import (  # type: ignore[import-not-found,import-untyped,unused-ignore]
    ChannelState,
    Entity,
    EntityType,
    SessionState,
)
from telethon.sessions import (  # type: ignore[import-not-found,import-untyped,unused-ignore]
    StringSession,
)

from selfmcp_tg import __version__
from selfmcp_tg import adapter as A

DIALOG_SCAN = 300
CONNECT_TIMEOUT_S = 25.0
_NOT_AUTHORIZED = (errors.AuthKeyUnregisteredError, errors.SessionRevokedError,
                   errors.SessionExpiredError, errors.UserDeactivatedError,
                   errors.UserDeactivatedBanError, errors.AuthKeyDuplicatedError,
                   errors.UnauthorizedError)
_NOT_FOUND = (errors.UsernameNotOccupiedError, errors.UsernameInvalidError,
              errors.PeerIdInvalidError, errors.ChannelInvalidError,
              errors.ChannelPrivateError, errors.ChatIdInvalidError,
              errors.MessageIdInvalidError)


def translate(exc: BaseException) -> Exception:
    """Telethon error -> adapter error with a message that is safe to show."""
    if isinstance(exc, errors.FloodWaitError | errors.FloodPremiumWaitError
                  | errors.SlowModeWaitError):
        return A.FloodWait(int(getattr(exc, "seconds", 0) or 1))
    if isinstance(exc, errors.SessionPasswordNeededError):
        return A.PasswordNeeded("two-step verification is on")
    if isinstance(exc, errors.PhoneCodeInvalidError | errors.PhoneCodeEmptyError):
        return A.CodeInvalid("wrong code")
    if isinstance(exc, errors.PhoneCodeExpiredError):
        return A.CodeExpired("the code expired")
    if isinstance(exc, errors.PasswordHashInvalidError):
        return A.PasswordInvalid("wrong password")
    if isinstance(exc, errors.PhoneNumberInvalidError | errors.PhoneNumberBannedError
                  | errors.PhoneNumberUnoccupiedError):
        return A.PhoneInvalid("Telegram does not accept this phone number")
    if isinstance(exc, _NOT_FOUND):
        return A.NotFound("Telegram does not know this chat or message")
    if isinstance(exc, _NOT_AUTHORIZED):
        return A.NotAuthorized("the Telegram session is not valid any more")
    if isinstance(exc, errors.RPCError):
        name = type(exc).__name__.removesuffix("Error")
        return A.AdapterError(f"Telegram refused the request ({name})")
    if isinstance(exc, ValueError):  # Telethon: entity not found in its cache
        return A.NotFound("Telegram does not know this chat")
    return exc if isinstance(exc, Exception) else A.AdapterError("Telegram request failed")


def mapped[**P, R](fn: Callable[P, Coroutine[Any, Any, R]],
                   ) -> Callable[P, Coroutine[Any, Any, R]]:
    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except A.AdapterError:
            raise
        except (errors.RPCError, ValueError) as exc:
            raise translate(exc) from None
    return wrapper


def chat_kind(entity: Any) -> str:
    if isinstance(entity, tl.User):
        return "bot" if entity.bot else "private"
    if isinstance(entity, tl.Channel):
        return "group" if entity.megagroup else "channel"
    return "group"


def to_account(user: Any) -> A.Account:
    return A.Account(id=int(user.id), name=utils.get_display_name(user),
                     username=user.username or "", phone=user.phone or "")


def to_media(msg: Any) -> A.Media | None:
    if msg.media is None or isinstance(msg.media, tl.MessageMediaWebPage):
        return None
    f = msg.file
    if f is None:
        return A.Media(kind="other")
    kind = ("photo" if msg.photo else "voice" if msg.voice else "video" if msg.video
            else "document")
    return A.Media(kind=kind, name=f.name or "", mime=f.mime_type or "application/octet-stream",
                   size=int(f.size or 0))


def export_box(client: Any) -> dict[str, Any]:
    ss, cs = client._message_box.session_state()
    channels: dict[str, dict[str, int]] = {}
    for cid, pts in cs.items():
        ent = client._mb_entity_cache.get(cid)
        if ent is not None:
            channels[str(cid)] = {"pts": int(pts), "hash": int(ent.hash)}
    date = ss["date"]
    return {"pts": int(ss["pts"]), "qts": int(ss["qts"]), "seq": int(ss["seq"]),
            "date": int(date.timestamp()) if isinstance(date, dt.datetime) else int(date),
            "channels": channels}


def load_box(client: Any, state: Mapping[str, Any]) -> bool:
    """Put saved counters into Telethon's message box. False = nothing usable."""
    try:
        pts, qts = int(state["pts"]), int(state.get("qts", 0))
        date, seq = int(state["date"]), int(state.get("seq", 0))
        raw = state.get("channels") or {}
        chans = [(int(k), int(v["pts"]), int(v["hash"])) for k, v in raw.items()]
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    if pts <= 0:
        return False
    client._message_box.load(SessionState(0, 0, False, pts, qts, date, seq, None),
                             [ChannelState(cid, cpts) for cid, cpts, _ in chans])
    for cid, _, access_hash in chans:
        client._mb_entity_cache.put(Entity(EntityType.CHANNEL, cid, access_hash))
    return True


class TelethonAdapter:
    def __init__(self, api_id: int, api_hash: str, session: str = "") -> None:
        self._api = (api_id, api_hash)
        self._session = session
        self._c: Any = None
        self._warmed = False

    def _client(self) -> Any:
        if self._c is None:  # built lazily: Telethon wants a running event loop
            self._c = TelegramClient(
                StringSession(self._session or None), self._api[0], self._api[1],
                flood_sleep_threshold=0, device_model="SelfMCP connector",
                system_version="1", app_version=__version__, receive_updates=True)
            self._c.parse_mode = None  # plain text: nothing a model writes is markup
        return self._c

    # ---- connection and login
    @mapped
    async def connect(self) -> None:
        # Telethon retries a dead route for over a minute; a setup page must not hang so long
        try:
            await asyncio.wait_for(self._client().connect(), CONNECT_TIMEOUT_S)
        except TimeoutError:
            with contextlib.suppress(Exception):
                await self._client().disconnect()
            raise

    async def disconnect(self) -> None:
        if self._c is not None:
            await self._c.disconnect()

    @mapped
    async def is_authorized(self) -> bool:
        return bool(await self._client().is_user_authorized())

    @mapped
    async def send_code(self, phone: str) -> None:
        await self._client().send_code_request(phone)

    @mapped
    async def sign_in_code(self, phone: str, code: str) -> A.Account:
        return to_account(await self._client().sign_in(phone, code))

    @mapped
    async def sign_in_password(self, password: str) -> A.Account:
        return to_account(await self._client().sign_in(password=password))

    def export_session(self) -> str:
        return str(self._client().session.save())

    @mapped
    async def me(self) -> A.Account:
        user = await self._client().get_me()
        if user is None:
            raise A.NotAuthorized("the Telegram session is not valid any more")
        return to_account(user)

    def dc_address(self) -> str | None:
        return self._c.session.server_address if self._c is not None else None

    # ---- updates
    @mapped
    async def start_updates(self, state: Mapping[str, Any] | None,
                            handler: A.MessageHandler) -> None:
        client = self._client()

        async def on_new(event: Any) -> None:
            await handler(await self._message(event.message))

        client.add_event_handler(on_new, events.NewMessage())
        if state and load_box(client, state):
            await client.catch_up()

    def export_state(self) -> dict[str, Any]:
        return export_box(self._client())

    # ---- data
    async def _entity(self, chat_id: int) -> Any:
        client = self._client()
        try:
            return await client.get_input_entity(chat_id)
        except ValueError:
            if self._warmed:
                raise
        self._warmed = True  # a string session starts with no entities: load dialogs once
        await client.get_dialogs(limit=DIALOG_SCAN)
        return await client.get_input_entity(chat_id)

    async def _message(self, msg: Any) -> A.Message:
        chat = msg.chat or await msg.get_chat()
        sender = msg.sender or await msg.get_sender() or chat
        reply = msg.reply_to.reply_to_msg_id if msg.reply_to is not None and hasattr(
            msg.reply_to, "reply_to_msg_id") else None
        return A.Message(
            id=int(msg.id), chat_id=int(msg.chat_id),
            chat_title=utils.get_display_name(chat) if chat is not None else str(msg.chat_id),
            sender_id=int(msg.sender_id or msg.chat_id),
            sender_name=utils.get_display_name(sender) if sender is not None else "",
            text=msg.message or "", date=int(msg.date.timestamp()) if msg.date else 0,
            outgoing=bool(msg.out), chat_kind=chat_kind(chat), reply_to=reply,
            media=to_media(msg))

    async def _messages(self, rows: Any) -> list[A.Message]:
        return [await self._message(m) for m in rows if isinstance(m, tl.Message)]

    def _chat(self, entity: Any, unread: int = 0) -> A.Chat:
        return A.Chat(id=int(utils.get_peer_id(entity)), title=utils.get_display_name(entity),
                      kind=chat_kind(entity), username=getattr(entity, "username", None) or "",
                      unread=unread)

    @mapped
    async def chats(self, *, limit: int, query: str = "") -> list[A.Chat]:
        q = query.casefold()
        out: list[A.Chat] = []
        async for d in self._client().iter_dialogs(limit=DIALOG_SCAN if q else limit):
            chat = self._chat(d.entity, int(d.unread_count or 0))
            if not q or q in chat.title.casefold() or q in chat.username.casefold():
                out.append(chat)
                if len(out) >= limit:
                    break
        self._warmed = True
        return out

    @mapped
    async def resolve(self, ref: str) -> A.Chat:
        return self._chat(await self._client().get_entity(ref))

    @mapped
    async def history(self, chat_id: int, *, limit: int, before_id: int = 0) -> list[A.Message]:
        rows = await self._client().get_messages(await self._entity(chat_id), limit=limit,
                                                 offset_id=before_id)
        return await self._messages(rows)

    @mapped
    async def search(self, query: str, *, chat_id: int | None, limit: int) -> list[A.Message]:
        entity = await self._entity(chat_id) if chat_id is not None else None
        return await self._messages(
            await self._client().get_messages(entity, limit=limit, search=query))

    async def _raw(self, chat_id: int, message_id: int) -> Any:
        msg = await self._client().get_messages(await self._entity(chat_id), ids=message_id)
        if not isinstance(msg, tl.Message):
            raise A.NotFound(f"no message {message_id} in this chat")
        return msg

    @mapped
    async def get_message(self, chat_id: int, message_id: int) -> A.Message:
        return await self._message(await self._raw(chat_id, message_id))

    @mapped
    async def download(self, chat_id: int, message_id: int, *,
                       max_bytes: int) -> tuple[A.Media, bytes]:
        msg = await self._raw(chat_id, message_id)
        media = to_media(msg)
        if media is None or msg.file is None:
            raise A.NotFound("this message has no file")
        if media.size > max_bytes:
            raise A.AdapterError(f"the file is larger than {max_bytes} bytes")
        data = await self._client().download_media(msg, file=bytes)
        if not isinstance(data, bytes):
            raise A.AdapterError("Telegram did not return the file")
        return media, data

    @mapped
    async def send(self, chat_id: int, text: str, *, reply_to: int | None = None) -> A.Message:
        msg = await self._client().send_message(
            await self._entity(chat_id), text, reply_to=reply_to, parse_mode=None,
            link_preview=False)
        return await self._message(msg)

    @mapped
    async def forward(self, from_chat_id: int, message_ids: list[int],
                      to_chat_id: int) -> list[A.Message]:
        rows = await self._client().forward_messages(
            await self._entity(to_chat_id), message_ids,
            from_peer=await self._entity(from_chat_id))
        return await self._messages([r for r in rows if r is not None])

"""IMAP over implicit TLS (aioimaplib), optionally through the egress-proxy tunnel.

Every command argument built from tool input goes through ``astring`` (no CR/LF, no NUL;
ASCII as an escaped quoted string, anything else as a synchronizing literal ``{n}`` with
``CHARSET UTF-8``, because RFC 3501 quoted strings are 7-bit), so a model cannot inject
IMAP commands. Reads use ``BODY.PEEK`` so a read tool never changes flags.
"""

from __future__ import annotations

import asyncio
import base64
import re
import socket
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

import aioimaplib

from selfmcp_mail import net
from selfmcp_mail.settings import Settings

HEADER_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID"
_FETCH_START = re.compile(rb"^(\d+) FETCH \(")
_UID = re.compile(rb"\bUID (\d+)")
_SIZE = re.compile(rb"\bRFC822\.SIZE (\d+)")
_FLAGS = re.compile(rb"\bFLAGS \(([^)]*)\)")
_INTERNALDATE = re.compile(rb'\bINTERNALDATE "([^"]+)"')
_UIDVALIDITY = re.compile(rb"\[UIDVALIDITY (\d+)\]")
_UIDNEXT = re.compile(rb"\[UIDNEXT (\d+)\]")


class ImapError(Exception):
    """An IMAP failure; the message is safe to show (never contains credentials)."""


class AuthFailed(ImapError):
    pass


def quote(value: str) -> str:
    """An IMAP quoted string. CR, LF and NUL are refused, never stripped."""
    if any(c in value for c in "\r\n\0"):
        raise ValueError("line breaks are not allowed here")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass(frozen=True)
class Literal:
    """A synchronizing IMAP literal (RFC 3501 §4.3), for non-ASCII search criteria."""

    data: bytes


def astring(value: str) -> str | Literal:
    """A search argument: quoted when 7-bit, else a UTF-8 literal. CR/LF/NUL refused."""
    if any(c in value for c in "\r\n\0"):
        raise ValueError("line breaks are not allowed here")
    return quote(value) if value.isascii() else Literal(value.encode("utf-8"))


def literal_segments(criteria: list[str | Literal]) -> tuple[list[str], list[bytes]]:
    """Split ``CHARSET UTF-8 <criteria>`` at each literal: the first command line (ending
    in ``{n}``) and the bytes to write after each ``+`` continuation from the server."""
    head: list[str] = ["CHARSET", "UTF-8"]
    parts: list[bytes] = []
    cur: list[str] = head
    pending: bytes | None = None
    for c in criteria:
        if isinstance(c, Literal):
            cur.append(f"{{{len(c.data)}}}")
            if pending is not None:
                parts.append(pending + (" " + " ".join(cur)).encode())
            pending, cur = c.data, []
        else:
            cur.append(c)
    if pending is not None:
        tail = (" " + " ".join(cur)) if cur else ""
        parts.append(pending + tail.encode() + b"\r\n")
    return head, parts


def encode_mailbox(name: str) -> str:
    """Modified UTF-7 (RFC 3501 §5.1.3), quoted."""
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            raw = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buf.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return quote("".join(out))


@dataclass
class FetchItem:
    seq: int
    uid: int | None = None
    flags: list[str] = field(default_factory=list)
    size: int | None = None
    internaldate: str | None = None
    literal: bytes = b""


def _attrs(item: FetchItem, line: bytes) -> None:
    if (m := _UID.search(line)) is not None:
        item.uid = int(m.group(1))
    if (m := _SIZE.search(line)) is not None:
        item.size = int(m.group(1))
    if (m := _FLAGS.search(line)) is not None:
        item.flags = m.group(1).decode(errors="replace").split()
    if (m := _INTERNALDATE.search(line)) is not None:
        item.internaldate = m.group(1).decode(errors="replace")


def parse_fetch(lines: list[Any]) -> list[FetchItem]:
    """aioimaplib FETCH lines: ``b'N FETCH (... {n}'``, ``bytearray(literal)``, ``b')'``."""
    items: list[FetchItem] = []
    cur: FetchItem | None = None
    for line in lines:
        if isinstance(line, bytearray):
            if cur is not None:
                cur.literal += bytes(line)
            continue
        if not isinstance(line, bytes):
            continue
        m = _FETCH_START.match(line)
        if m is not None:
            cur = FetchItem(seq=int(m.group(1)))
            items.append(cur)
            _attrs(cur, line)
        elif cur is not None:
            _attrs(cur, line)
    return items


class _Protocol(aioimaplib.IMAP4ClientProtocol):  # type: ignore[misc]  # untyped library
    """Adds literal arguments for SEARCH: aioimaplib sends literals only for APPEND."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.literal_parts: list[bytes] = []

    def _continuation(self, line: bytes) -> None:
        if self.literal_parts and self.transport is not None:
            self.transport.write(self.literal_parts.pop(0))
            return
        super()._continuation(line)


class _IMAP(aioimaplib.IMAP4):  # type: ignore[misc]  # untyped library  # type: ignore[misc]  # untyped library
    """IMAP4 over TLS on an optional pre-connected (tunnelled) socket."""

    def __init__(self, host: str, port: int, *, sock: socket.socket | None,
                 ssl_context: ssl.SSLContext, timeout: float) -> None:
        self._sock = sock
        super().__init__(host=host, port=port, timeout=timeout, ssl_context=ssl_context)

    def create_client(self, host: str, port: int, loop: asyncio.AbstractEventLoop | None,
                      conn_lost_cb: Any = None, ssl_context: ssl.SSLContext | None = None) -> None:
        local_loop = loop if loop is not None else asyncio.get_running_loop()
        self.protocol = _Protocol(local_loop, conn_lost_cb)
        if self._sock is not None:
            coro = local_loop.create_connection(lambda: self.protocol, sock=self._sock,
                                                ssl=ssl_context, server_hostname=host)
        else:
            coro = local_loop.create_connection(lambda: self.protocol, host, port,
                                                ssl=ssl_context)
        self._client_task = local_loop.create_task(coro)


class Session:
    def __init__(self, client: _IMAP, settings: Settings) -> None:
        self.c = client
        self.s = settings
        self.selected: str | None = None
        self.uidvalidity: int | None = None
        self.uidnext: int | None = None

    async def select(self, mailbox: str | None = None) -> None:
        name = mailbox or self.s.mailbox
        if self.selected == name:
            return
        r = await self.c.examine(encode_mailbox(name))  # read-only: no \Seen changes
        if r.result != "OK":
            raise ImapError(f"mailbox {name!r} cannot be opened")
        # aioimaplib tracks the state only for its own select(); EXAMINE selects too
        self.c.protocol.state = aioimaplib.SELECTED
        self.selected = name
        self.uidvalidity = self.uidnext = None
        for line in r.lines:
            if isinstance(line, bytes):
                if (m := _UIDVALIDITY.search(line)) is not None:
                    self.uidvalidity = int(m.group(1))
                if (m := _UIDNEXT.search(line)) is not None:
                    self.uidnext = int(m.group(1))

    async def uid_search(self, criteria: list[str | Literal]) -> list[int]:
        if any(isinstance(c, Literal) for c in criteria):
            head, parts = literal_segments(criteria)
            proto = self.c.protocol
            proto.literal_parts = parts
            try:
                r = await self.c.uid_search(*head, charset=None)
            finally:
                proto.literal_parts = []
        else:
            r = await self.c.uid_search(*criteria, charset=None)
        if r.result != "OK":
            raise ImapError("search was refused by the server")
        uids: list[int] = []
        for line in r.lines:
            if isinstance(line, bytes) and line and not line.endswith(b"completed."):
                uids += [int(x) for x in line.split() if x.isdigit()]
        return sorted(set(uids))

    async def uid_fetch(self, uids: list[int], parts: str) -> list[FetchItem]:
        if not uids:
            return []
        r = await self.c.uid("fetch", ",".join(str(u) for u in uids), parts)
        if r.result != "OK":
            raise ImapError("fetch was refused by the server")
        return parse_fetch(r.lines)

    async def list_mailboxes(self) -> list[str]:
        r = await self.c.list('""', '"*"')
        if r.result != "OK":
            raise ImapError("listing mailboxes was refused")
        names: list[str] = []
        for line in r.lines:
            if not isinstance(line, bytes) or (m := _LIST.match(line)) is None:
                continue
            raw = m.group(1).decode(errors="replace")
            if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
                raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            names.append(_decode_mailbox(raw))
        return names


_LIST = re.compile(rb'^\([^)]*\) (?:"(?:[^"\\]|\\.)*"|NIL) (.+)$')


def _decode_mailbox(name: str) -> str:
    out, i = [], 0
    while i < len(name):
        if name[i] == "&":
            j = name.find("-", i)
            if j == -1:
                out.append(name[i:])
                break
            chunk = name[i + 1:j]
            if not chunk:
                out.append("&")
            else:
                b64 = chunk.replace(",", "/")
                b64 += "=" * (-len(b64) % 4)
                with suppress(ValueError, UnicodeDecodeError):
                    out.append(base64.b64decode(b64).decode("utf-16-be"))
            i = j + 1
        else:
            out.append(name[i])
            i += 1
    return "".join(out)


def xoauth2(user: str, token: str) -> bytes:
    return f"user={user}\x01auth=Bearer {token}\x01\x01".encode()


@asynccontextmanager
async def connect(settings: Settings, *, ssl_context: ssl.SSLContext | None = None,
                  env: dict[str, str] | None = None) -> AsyncIterator[Session]:
    if not settings.credentials_present():
        raise AuthFailed("no credentials: the owner must fill the secret slot")
    ctx = ssl_context or net.tls_context()
    try:
        sock = await net.open_socket(settings.imap_host, settings.imap_port,
                                     timeout=settings.timeout_s, env=env)
        client = _IMAP(settings.imap_host, settings.imap_port, sock=sock, ssl_context=ctx,
                       timeout=settings.timeout_s)
        await client.wait_hello_from_server()
    except (OSError, TimeoutError, ssl.SSLError) as exc:
        raise ImapError(f"cannot reach {settings.imap_host}:{settings.imap_port}: "
                        f"{type(exc).__name__}") from None
    try:
        if settings.auth_method == "oauth":
            r = await client.xoauth2(settings.login, xoauth2(
                settings.login, settings.current_oauth_token()))
        else:
            r = await client.login(settings.login, settings.password)
        if r.result != "OK":
            raise AuthFailed("login failed: check the address and the app password")
        yield Session(client, settings)
    finally:
        with suppress(Exception):
            await asyncio.wait_for(client.logout(), 2)
        with suppress(Exception):
            if client.protocol is not None and client.protocol.transport is not None:
                client.protocol.transport.close()

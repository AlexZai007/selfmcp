"""Watcher, hostile HTML, IMAP literals and the OAuth token file without a mail server
(critic findings on ADR 0028: polling must survive errors, emits must respect the 20/s cap,
one crafted mail must not block the server)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aioimaplib
import pytest
from mcp import Client
from selfmcp_mail import imap, message, settings
from selfmcp_mail.server import build_server, search_criteria
from selfmcp_mail.watcher import Watcher

from selfmcp_connector_sdk import bridge

BASE = {"email": "alice@example.test", "imap_host": "imap.example.test",
        "smtp_host": "smtp.example.test"}


def raw_mail(subject: str, body: str = "hello", *, html: bool = False) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "bob@example.test", "alice@example.test", subject
    m.set_content(body, subtype="html" if html else "plain")
    return m.as_bytes()


class FakeMailbox:
    """Stands in for ``imap.connect``: one mailbox, UIDVALIDITY 1, scripted failures."""

    def __init__(self) -> None:
        self.messages: dict[int, bytes] = {}
        self.fail: list[BaseException] = []
        self.connects = 0

    def add(self, n: int) -> None:
        start = max(self.messages, default=0) + 1
        for uid in range(start, start + n):
            self.messages[uid] = raw_mail(f"m{uid}")

    @asynccontextmanager
    async def connect(self, *_: Any, **__: Any) -> AsyncIterator[Any]:
        self.connects += 1
        if self.fail:
            raise self.fail.pop(0)
        yield _FakeSession(self)


class _FakeSession:
    uidvalidity = 1

    def __init__(self, box: FakeMailbox) -> None:
        self.box = box

    async def select(self, mailbox: str | None = None) -> None:
        return None

    async def uid_search(self, criteria: list[Any]) -> list[int]:
        if criteria == ["ALL"]:
            return sorted(self.box.messages)
        low = int(str(criteria[1]).split(":")[0])
        return sorted(u for u in self.box.messages if u >= low)

    async def uid_fetch(self, uids: list[int], parts: str) -> list[imap.FetchItem]:
        return [imap.FetchItem(seq=u, uid=u, literal=self.box.messages[u]) for u in uids]


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> FakeMailbox:
    b = FakeMailbox()
    monkeypatch.setattr(imap, "connect", b.connect)
    return b


def watcher(tmp_path: Path, emit: Any) -> Watcher:
    s = settings.resolve({**BASE, "state_dir": str(tmp_path)}, env={"MAIL_PASSWORD": "pw"})
    w = Watcher(s, emit=emit)
    w.emit_interval_s = 0.0
    w.emit_backoff_s = 0.01
    return w


async def test_poll_loop_survives_abort_and_unexpected_errors(
        box: FakeMailbox, tmp_path: Path) -> None:
    events: list[int] = []
    all_in = asyncio.Event()

    async def emit(_: str, data: Mapping[str, Any]) -> None:
        events.append(int(data["uid"]))
        if len(events) == 3:
            all_in.set()

    w = watcher(tmp_path, emit)
    w.s = settings.Settings(**{**w.s.__dict__, "poll_interval_s": 0})  # type: ignore[arg-type]
    box.add(2)
    await w.poll_once()  # baseline
    box.fail = [aioimaplib.Abort("connection lost"), aioimaplib.CommandTimeout(None),
                RuntimeError("boom")]
    box.add(3)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop=stop))
    await asyncio.wait_for(all_in.wait(), 5)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert events == [3, 4, 5]
    assert w.status.polls >= 4 and w.status.state == "ok"


async def test_degraded_status_after_abort(box: FakeMailbox, tmp_path: Path) -> None:
    w = watcher(tmp_path, None)
    box.fail = [aioimaplib.Abort("connection lost")]
    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop=stop))
    while w.status.polls < 1:  # noqa: ASYNC110 - polls the status the loop updates
        await asyncio.sleep(0.01)
    assert w.status.state == "degraded" and not task.done()
    stop.set()
    await asyncio.wait_for(task, 5)


async def test_emits_respect_rate_cap_and_nothing_is_lost(box: FakeMailbox,
                                                         tmp_path: Path) -> None:
    sent: list[float] = []
    got: list[int] = []

    async def capped(_: str, data: Mapping[str, Any]) -> None:  # core: 20/s per instance
        now = time.monotonic()
        if len([t for t in sent if now - t < 1.0]) >= 20:
            raise bridge.BridgeError("HTTP Error 429: rate limited")
        sent.append(now)
        got.append(int(data["uid"]))

    w = watcher(tmp_path, capped)
    w.emit_interval_s = 0.1  # the production pace (EMIT_RATE = 10/s)
    await w.poll_once()  # baseline (empty)
    box.add(30)
    assert await w.poll_once() == 30
    assert got == list(range(1, 31)) and w.status.emit_failed == 0


async def test_refused_emit_keeps_rest_for_next_poll(box: FakeMailbox, tmp_path: Path) -> None:
    got: list[int] = []
    down = {"on": False}

    async def flaky(_: str, data: Mapping[str, Any]) -> None:
        if down["on"] and int(data["uid"]) >= 3:
            raise bridge.BridgeError("bridge unavailable")
        got.append(int(data["uid"]))

    w = watcher(tmp_path, flaky)
    await w.poll_once()
    box.add(5)
    down["on"] = True
    assert await w.poll_once() == 2  # 1, 2; 3 is refused after retries
    down["on"] = False
    assert await w.poll_once() == 3
    assert got == [1, 2, 3, 4, 5] and w.status.emit_failed == 1


async def test_health_reports_stopped_watcher(monkeypatch: pytest.MonkeyPatch,
                                              tmp_path: Path) -> None:
    async def dies(self: Watcher, *, stop: asyncio.Event | None = None) -> None:
        raise RuntimeError("gone")

    monkeypatch.setattr(Watcher, "run", dies)
    s = settings.resolve({**BASE, "state_dir": str(tmp_path)}, env={"MAIL_PASSWORD": "pw"})
    async with Client(build_server(s, watch=True)) as c:
        await asyncio.sleep(0.05)
        h = (await c.call_tool("__health", {})).structured_content
        assert h is not None
        assert (h["status"], h["reason"]) == ("degraded", "watcher stopped")


@pytest.mark.parametrize("body", ["<" * 1_000_000, "<script" * 150_000,
                                  "<script>" + "<" * 1_000_000, "<!--" * 250_000,
                                  "<a " * 350_000, "&#" * 500_000])
def test_hostile_html_is_linear(body: str) -> None:
    raw = raw_mail("x", body, html=True)
    t = time.perf_counter()
    message.parse_message(raw)
    message.snippet(raw)
    assert time.perf_counter() - t < 1.0


def test_html_to_text_shapes() -> None:
    f = message.html_to_text
    assert f("<p>a<br>b</p><script>evil()</script>") == "a\nb"
    assert f("<P>x &amp; y</P><STYLE>a{}</STYLE><div>z</div><!-- c -->w") == "x & y\nz\nw"
    assert f("a <b class='q'>bold</b> c<br/>d") == "a bold c\nd"
    assert f("ok <script>never closed") == "ok"


def test_non_ascii_search_uses_literals() -> None:
    crit = search_criteria(subject="Привет", sender="bob")
    assert crit == ["FROM", '"bob"', "SUBJECT", imap.Literal("Привет".encode())]
    head, parts = imap.literal_segments(["TEXT", imap.Literal(b"\xc3\xa9t\xc3\xa9"),
                                         "FROM", '"bob"', "SUBJECT", imap.Literal(b"ab")])
    assert head == ["CHARSET", "UTF-8", "TEXT", "{5}"]
    assert parts == [b"\xc3\xa9t\xc3\xa9 FROM \"bob\" SUBJECT {2}", b"ab\r\n"]
    with pytest.raises(ValueError):
        imap.astring("Привет\r\nA1 LOGOUT")


def test_oauth_token_reread_from_slot_file(tmp_path: Path) -> None:
    tok = tmp_path / "oauth_token"
    tok.write_text("tok-1\n")
    s = settings.resolve({**BASE, "provider": "gmail", "auth_method": "oauth",
                          "imap_host": "imap.gmail.com", "smtp_host": "smtp.gmail.com"},
                         env={"MAIL_OAUTH_TOKEN_FILE": str(tok)})
    assert s.credentials_present() and s.current_oauth_token() == "tok-1"
    tok.write_text("tok-2")  # core refreshed the slot
    assert s.current_oauth_token() == "tok-2"
    tok.unlink()
    assert not s.credentials_present()
    assert settings.resolve(BASE, env={}).oauth_token_file == ""

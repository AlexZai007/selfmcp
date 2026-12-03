"""Mail connector end to end against GreenMail (PLAN M2a WS-C4). No real accounts.

Every path uses verified TLS with a throwaway CA; the egress-proxy path goes through a
small in-test HTTP CONNECT proxy, the way ``{config.imap_host}`` is reached from an
``allow`` runner without DNS (ARCH §4.8).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aiosmtplib
import pytest
from mcp import Client
from selfmcp_mail import settings as st
from selfmcp_mail.server import build_from_config, build_server
from selfmcp_mail.watcher import EVENT_TYPE, Watcher
from selfmcp_mail_tests_greenmail import USERS  # type: ignore[import-not-found]

HERE = Path(__file__).resolve().parents[1]
pytestmark = [pytest.mark.mail, pytest.mark.connectors, pytest.mark.timeout(120)]


def cfg(gm: Any, tmp_path: Path, email: str = "alice@example.test", **kw: Any) -> dict[str, Any]:
    return {"email": email, "imap_host": "localhost", "imap_port": gm.imaps_port,
            "smtp_host": "localhost", "smtp_port": gm.smtps_port, "smtp_security": "ssl",
            "state_dir": str(tmp_path / "state"), **kw}


def settings_for(gm: Any, tmp_path: Path, user: str = "alice@example.test",
                 password: str | None = None, **kw: Any) -> st.Settings:
    pw = USERS[user] if password is None else password
    return st.resolve(cfg(gm, tmp_path, user, **kw), env={"MAIL_PASSWORD": pw})


async def deliver(gm: Any, *, to: str, subject: str, body: str = "hello",
                  attachment: bytes | None = None) -> None:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "bob@example.test", to, subject
    m.set_content(body)
    if attachment is not None:
        m.add_attachment(attachment, maintype="application", subtype="octet-stream",
                         filename="data.bin")
    await aiosmtplib.send(m, hostname="localhost", port=gm.smtps_port, use_tls=True,
                          tls_context=gm.ssl_context(), username="bob@example.test",
                          password="bob-pass")


async def wait_for(pred: Any, timeout: float = 10.0) -> Any:  # noqa: ASYNC109
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        got = await pred()
        if got or asyncio.get_running_loop().time() > deadline:
            return got
        await asyncio.sleep(0.2)


def server(gm: Any, tmp_path: Path, **kw: Any) -> Any:
    return build_server(settings_for(gm, tmp_path, **kw), ssl_context=gm.ssl_context())


async def search(c: Client, **args: Any) -> dict[str, Any]:
    r = await c.call_tool("search", args)
    assert not r.is_error, r.content
    assert isinstance(r.structured_content, dict)
    return r.structured_content


async def test_send_search_read_attachment(gm: Any, tmp_path: Path) -> None:
    token = uuid.uuid4().hex[:10]
    async with Client(server(gm, tmp_path)) as c:
        r = await c.call_tool("send", {"to": ["bob@example.test"], "subject": f"s-{token}",
                                       "body": f"body {token}"})
        assert not r.is_error, r.content
    async with Client(server(gm, tmp_path, user="bob@example.test")) as c:
        async def found() -> list[dict[str, Any]]:
            return (await search(c, subject=token))["messages"]

        msgs = await wait_for(found)
        assert len(msgs) == 1 and msgs[0]["from"].endswith("alice@example.test")
        assert msgs[0]["unseen"] is True
        r = await c.call_tool("read", {"uid": msgs[0]["uid"]})
        assert not r.is_error
        assert token in r.structured_content["body"]  # type: ignore[index]
        again = (await search(c, subject=token))["messages"][0]
        assert again["unseen"] is True, "read must not mark the message as seen"
        assert "INBOX" in (await c.call_tool("mailboxes", {})).structured_content["result"]  # type: ignore[index]

    await deliver(gm, to="alice@example.test", subject=f"att-{token}",
                  attachment=b"\x00\x01fixture-bytes")
    async with Client(server(gm, tmp_path)) as c:
        msgs = await wait_for(lambda: _msgs(c, f"att-{token}"))
        r = await c.call_tool("attachment", {"uid": msgs[0]["uid"], "index": 0})
        assert not r.is_error
        assert r.structured_content == {"filename": "data.bin",
                                        "mime": "application/octet-stream", "size": 15}
        assert r.content[1].type == "resource"  # type: ignore[union-attr]
        bad = await c.call_tool("attachment", {"uid": msgs[0]["uid"], "index": 3})
        assert bad.is_error


async def _msgs(c: Client, subject: str) -> list[dict[str, Any]]:
    return (await search(c, subject=subject))["messages"]


async def test_reply_threads_and_draft_alias(gm: Any, tmp_path: Path) -> None:
    token = uuid.uuid4().hex[:10]
    await deliver(gm, to="alice@example.test", subject=f"q-{token}")
    async with Client(server(gm, tmp_path)) as c:
        orig = (await wait_for(lambda: _msgs(c, f"q-{token}")))[0]
        r = await c.call_tool("draft", {"to": ["bob@example.test"],
                                        "subject": f"Re: q-{token}", "body": "answer",
                                        "reply_to_uid": orig["uid"]})
        assert not r.is_error, r.content
    async with Client(server(gm, tmp_path, user="bob@example.test")) as c:
        msgs = await wait_for(lambda: _msgs(c, f"Re: q-{token}"))
        raw = await c.call_tool("read", {"uid": msgs[0]["uid"]})
        assert not raw.is_error


async def test_injection_and_bad_input_are_tool_errors(gm: Any, tmp_path: Path) -> None:
    async with Client(server(gm, tmp_path)) as c:
        for args in ({"query": "x\r\nA9 DELETE INBOX"}, {"mailbox": "IN\r\nBOX"},
                     {"since": "soon"}):
            assert (await c.call_tool("search", args)).is_error
        r = await c.call_tool("send", {"to": ["bob@example.test\r\nBcc: eve@example.test"],
                                       "subject": "x", "body": "y"})
        assert r.is_error
        assert (await c.call_tool("read", {"uid": 999999})).is_error
        assert "INBOX" in (await c.call_tool("mailboxes", {})).structured_content["result"]  # type: ignore[index]


async def test_setup_and_health(gm: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    async with Client(server(gm, tmp_path)) as c:
        r = await c.call_tool("__setup", {"session": "st_1"})
        assert r.structured_content == {"status": "done", "secret_outputs": {},
                                        "account_label": "alice@example.test"}
        assert (await c.call_tool("__health", {})).structured_content == {"status": "ok"}
    wrong = "wrong-pass-7f3a"
    async with Client(server(gm, tmp_path, password=wrong)) as c:
        r = await c.call_tool("__setup", {"session": "st_2"})
        assert r.structured_content["status"] == "error"  # type: ignore[index]
        assert "login failed" in r.structured_content["message"]  # type: ignore[index]
        s = await c.call_tool("search", {})
        assert s.is_error and wrong not in str(s.content)
    async with Client(server(gm, tmp_path, password="")) as c:
        h = (await c.call_tool("__health", {})).structured_content
        assert h["status"] == "auth_required"  # type: ignore[index]
    assert wrong not in caplog.text and "alice-pass" not in caplog.text


async def test_bad_config_starts_and_reports(tmp_path: Path) -> None:
    srv = build_from_config({"email": "nope"}, secrets_env={})
    async with Client(srv) as c:
        h = (await c.call_tool("__health", {})).structured_content
        assert h["status"] == "error" and "email" in h["reason"]  # type: ignore[index]
        assert (await c.call_tool("search", {})).is_error
        r = (await c.call_tool("__setup", {"session": "s"})).structured_content
        assert r["status"] == "error"  # type: ignore[index]


async def test_starttls_required_never_plain(gm: Any, tmp_path: Path) -> None:
    # GreenMail's port 3025 offers no STARTTLS: the connector must refuse, not fall back.
    s = settings_for(gm, tmp_path, smtp_port=gm.smtp_port, smtp_security="starttls")
    async with Client(build_server(s, ssl_context=gm.ssl_context())) as c:
        r = await c.call_tool("send", {"to": ["bob@example.test"], "subject": "x",
                                       "body": "y"})
        assert r.is_error


async def test_untrusted_certificate_refused(gm: Any, tmp_path: Path) -> None:
    async with Client(build_server(settings_for(gm, tmp_path))) as c:  # system CAs only
        r = await c.call_tool("search", {})
        assert r.is_error and "cannot reach" in r.content[0].text  # type: ignore[union-attr]


async def test_watcher_baseline_then_events(gm: Any, tmp_path: Path) -> None:
    got: list[tuple[str, Mapping[str, Any]]] = []

    async def emit(t: str, data: Mapping[str, Any]) -> None:
        got.append((t, dict(data)))

    token = uuid.uuid4().hex[:10]
    await deliver(gm, to="bob@example.test", subject=f"old-{token}")
    w = Watcher(settings_for(gm, tmp_path, user="bob@example.test"), emit=emit,
                ssl_context=gm.ssl_context())
    assert await w.poll_once() == 0, "first poll only records a baseline"
    await deliver(gm, to="bob@example.test", subject=f"new-{token}", body="preview text")

    async def polled() -> int:
        return await w.poll_once()

    assert await wait_for(polled) == 1
    t, data = got[0]
    assert t == EVENT_TYPE and data["subject"] == f"new-{token}"
    assert data["preview"] == "preview text" and set(data) == {
        "mailbox", "uid", "from", "subject", "preview"}
    assert await w.poll_once() == 0, "no duplicates"
    w2 = Watcher(w.s, emit=emit, ssl_context=gm.ssl_context())  # restart: state in volume
    assert await w2.poll_once() == 0
    assert "preview" not in (tmp_path / "state" / "mail-state.json").read_text()


async def test_service_mode_lifespan_emits(gm: Any, tmp_path: Path) -> None:
    got: list[str] = []

    async def emit(t: str, data: Mapping[str, Any]) -> None:
        got.append(str(data["subject"]))

    token = uuid.uuid4().hex[:10]
    s = settings_for(gm, tmp_path, user="bob@example.test")
    s = st.Settings(**{**s.__dict__, "poll_interval_s": 1})  # test-only fast poll
    srv = build_server(s, watch=True, emit=emit, ssl_context=gm.ssl_context())
    async with Client(srv) as c:
        await asyncio.sleep(1.5)
        await deliver(gm, to="bob@example.test", subject=f"svc-{token}")

        async def seen() -> bool:
            return f"svc-{token}" in got

        assert await wait_for(seen, 15)
        h = (await c.call_tool("__health", {})).structured_content
        assert h["status"] == "ok" and h["emitted"] >= 1  # type: ignore[index]


class ConnectProxy:
    """Minimal HTTP CONNECT proxy that records targets and allows a fixed set."""

    def __init__(self, allowed: dict[str, int]) -> None:
        self.allowed = allowed  # "host:port" -> real local port
        self.targets: list[str] = []
        self.server: asyncio.Server | None = None

    async def __aenter__(self) -> ConnectProxy:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self.server is not None
        self.server.close()

    @property
    def url(self) -> str:
        assert self.server is not None
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        head = await r.readuntil(b"\r\n\r\n")
        target = head.split(b" ")[1].decode()
        self.targets.append(target)
        port = self.allowed.get(target)
        if port is None:
            w.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            await w.drain()
            w.close()
            return
        ur, uw = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await w.drain()

        async def pipe(a: asyncio.StreamReader, b: asyncio.StreamWriter) -> None:
            try:
                while data := await a.read(65536):
                    b.write(data)
                    await b.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                b.close()

        await asyncio.gather(pipe(r, uw), pipe(ur, w))


async def test_egress_proxy_tunnel(gm: Any, tmp_path: Path) -> None:
    token = uuid.uuid4().hex[:10]
    allowed = {f"localhost:{gm.imaps_port}": gm.imaps_port,
               f"localhost:{gm.smtps_port}": gm.smtps_port}
    async with ConnectProxy(allowed) as proxy:
        env = {"HTTPS_PROXY": proxy.url}
        srv = build_server(settings_for(gm, tmp_path), ssl_context=gm.ssl_context(), env=env)
        async with Client(srv) as c:
            r = await c.call_tool("send", {"to": ["alice@example.test"],
                                           "subject": f"px-{token}", "body": "via proxy"})
            assert not r.is_error, r.content
            assert await wait_for(lambda: _msgs(c, f"px-{token}"))
        assert set(proxy.targets) == set(allowed), "every connection used the tunnel"

    async with ConnectProxy({}) as deny:  # host not on the allow-list: refused, no bypass
        srv = build_server(settings_for(gm, tmp_path), ssl_context=gm.ssl_context(),
                           env={"HTTPS_PROXY": deny.url})
        async with Client(srv) as c:
            r = await c.call_tool("search", {})
            assert r.is_error
        assert deny.targets == [f"localhost:{gm.imaps_port}"]


async def test_manifest_entrypoint_over_stdio(gm: Any, tmp_path: Path) -> None:
    """Run the connector the way a runner does: manifest args with `{config.x}` filled in,
    the secret slot as env, the system trust store replaced via SSL_CERT_FILE."""
    import os
    import re
    import sys

    import yaml
    from mcp import StdioServerParameters

    here = HERE
    m = yaml.safe_load((here / "selfmcp.connector.yaml").read_text())
    config = {k: p.get("default", "") for k, p in m["config"]["properties"].items()}
    config |= {"email": "alice@example.test", "imap_host": "localhost",
               "imap_port": gm.imaps_port, "smtp_host": "localhost",
               "smtp_port": gm.smtps_port}
    args = [re.sub(r"\{config\.(\w+)\}", lambda x: str(config[x.group(1)]), a)
            for a in m["entrypoint"]["args"]]
    args = [a if a != "/var/lib/connector" else str(tmp_path / "vol") for a in args]
    sdk = here.parents[1] / "packages" / "connector-sdk" / "src"
    env = {**os.environ, "MAIL_PASSWORD": USERS["alice@example.test"],
           "SSL_CERT_FILE": str(gm.ca_file), "SELFMCP_BRIDGE_URL": "http://127.0.0.1:9",
           "PYTHONPATH": os.pathsep.join([str(here / "src"), str(sdk)])}
    assert m["entrypoint"]["command"] == "python"
    params = StdioServerParameters(command=sys.executable, args=args, env=env)
    async with Client(params) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert {"search", "read", "attachment", "mailboxes", "draft", "send"} <= names
        r = await c.call_tool("__setup", {"session": "st_x"})
        assert r.structured_content["status"] == "done"  # type: ignore[index]


async def test_non_ascii_search_sends_literals(gm: Any, tmp_path: Path) -> None:
    # Non-ASCII criteria go as `CHARSET UTF-8` + synchronizing literals (RFC 3501), never
    # as 8-bit quoted strings; the server must accept the command and match the body.
    token = uuid.uuid4().hex[:10]
    await deliver(gm, to="alice@example.test", subject=f"cyr-{token}",
                  body=f"Привет, мир {token}")
    async with Client(server(gm, tmp_path)) as c:
        msgs = await wait_for(lambda: _msgs(c, f"cyr-{token}"))
        assert len(msgs) == 1
        hit = await search(c, query="мир", subject=f"cyr-{token}")
        assert [m["uid"] for m in hit["messages"]] == [msgs[0]["uid"]]
        miss = await search(c, query="Пока", subject=f"cyr-{token}")
        assert miss["messages"] == []

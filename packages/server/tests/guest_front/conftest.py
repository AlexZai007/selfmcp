"""Guest front stack: real dispatcher, outbox, notes, spaces and guest front over memory
stores, one granted non-builtin tool provider, a local SMTP sink for sign-in codes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts import ToolResult
from selfmcp_core.contracts.spaces import LinkPerms, SecretGrant, ToolGrant
from selfmcp_core.logging import ScrubbingJsonFormatter
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeCatalogStore, StaticToolProvider, tool_def

# Built at run time so no secret-shaped literal sits in the repository.
SECRET = "svc-" + "Q7".join(["k", "z", "m", "p", "w", "r", "t"]) + "-value"
PUBLIC = "http://127.0.0.1:8765"


class SmtpSink:
    """A minimal local SMTP server (no TLS, no auth): keeps every message's raw text."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.server: asyncio.base_events.Server | None = None
        self.port = 0

    async def _session(self, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter) -> None:
        def say(line: str) -> None:
            writer.write((line + "\r\n").encode())

        say("220 sink ready")
        await writer.drain()
        while True:
            raw = await reader.readline()
            if not raw:
                break
            cmd = raw.decode(errors="replace").strip().upper()
            if cmd.startswith(("EHLO", "HELO")):
                say("250 sink")
            elif cmd == "DATA":
                say("354 go")
                await writer.drain()
                body = []
                while True:
                    line = (await reader.readline()).decode(errors="replace")
                    if line in (".\r\n", ".\n", ""):
                        break
                    body.append(line)
                self.messages.append("".join(body))
                say("250 ok")
            elif cmd == "QUIT":
                say("221 bye")
                await writer.drain()
                break
            else:
                say("250 ok")
            await writer.drain()
        writer.close()

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._session, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    def last_code(self) -> str:
        m = re.search(r"Code: (\d{8})", self.messages[-1])
        assert m, self.messages[-1]
        return m.group(1)


@dataclass
class GuestStack:
    app: Any
    ctx: Any
    sent: list[dict[str, Any]]
    provider: StaticToolProvider
    sink: SmtpSink
    logs: list[str] = field(default_factory=list)
    base: str = ""

    @property
    def services(self) -> Any:
        return self.ctx.services

    @property
    def spaces(self) -> Any:
        return self.services.spaces.service


class _Capture(logging.Handler):
    def __init__(self, out: list[str]) -> None:
        super().__init__(logging.DEBUG)
        self.out = out
        self.setFormatter(ScrubbingJsonFormatter(as_json=True))

    def emit(self, record: logging.LogRecord) -> None:
        self.out.append(self.format(record))


def tools() -> list[Any]:
    return [
        tool_def("lookup", "Look up an order with the service key.", effect="read",
                 secret_slots=("/token",),
                 schema={"type": "object", "properties": {
                     "order": {"type": "string"}, "token": {}}, "required": ["order"]}),
        tool_def("send_message", "Send a message to a customer.", effect="send",
                 schema={"type": "object", "properties": {"text": {"type": "string"}},
                         "required": ["text"]}),
        tool_def("hidden_tool", "Not granted to anyone.", effect="read"),
    ]


@pytest.fixture
async def gstack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GuestStack]:
    from selfmcp_server.app import create_app

    sink = SmtpSink()
    await sink.start()
    for k in ("GATEWAY", "OUTBOX", "CALLLOG", "SPACES", "GUEST"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_NOTES_INDEX", "memory")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    monkeypatch.setenv("SELFMCP_GATEWAY_SECRET_BINDINGS", json.dumps({"svc/token": ["u_tb"]}))
    monkeypatch.setenv("SELFMCP_GUEST_MAIL_HOST", "127.0.0.1")
    monkeypatch.setenv("SELFMCP_GUEST_MAIL_PORT", str(sink.port))
    monkeypatch.setenv("SELFMCP_GUEST_MAIL_STARTTLS", "false")
    monkeypatch.setenv("SELFMCP_GUEST_MAIL_SENDER", "selfmcp@example.org")
    data = tmp_path / "data"
    (data / "secrets").mkdir(parents=True)
    (data / "secrets" / "dev.env").write_text(f"svc/token={SECRET}\n", encoding="utf-8")
    settings = Settings(env="test", use_fakes=False, data_dir=data, log_json=True,
                        public_url=PUBLIC)
    sent: list[dict[str, Any]] = []

    async def lookup(args: dict[str, Any], ctx: Any) -> ToolResult:
        tok = args.get("token")
        # a careless upstream that echoes the key it was given
        return ToolResult.text(f"order {args['order']} ok (key {tok})",
                               structured={"order": args["order"], "key_len": len(str(tok))})

    async def send(args: dict[str, Any], ctx: Any) -> ToolResult:
        sent.append(args)
        return ToolResult.text("sent")

    prov = StaticToolProvider("tb", tools(), handlers={"lookup": lookup,
                                                      "send_message": send}, kind="remote")
    prov.trust = "first_party"  # type: ignore[attr-defined]
    prov.egress = "none"  # type: ignore[attr-defined]

    def builtin(ctx: Any) -> None:
        ctx.add_builtin_provider(prov)

    app = create_app(settings, modules=[
        "selfmcp_server.calllog", "selfmcp_server.modules.outbox", "selfmcp_server.gateway",
        "selfmcp_server.modules.notes", builtin, "selfmcp_server.modules.spaces",
        "selfmcp_server.guest_front", "selfmcp_server.mcp_front"],
        services={"catalog": FakeCatalogStore()})
    logs: list[str] = []
    cap = _Capture(logs)
    root = logging.getLogger()
    root.addHandler(cap)
    old = root.level
    root.setLevel(logging.INFO)
    stack = GuestStack(app, app.state.ctx, sent, prov, sink, logs)
    from selfmcp_server.mcp_front.testing import serve

    try:
        async with serve(app) as mcp:
            stack.base = mcp.removesuffix("/mcp")
            yield stack
    finally:
        root.removeHandler(cap)
        root.setLevel(old)
        await sink.stop()


async def share(stack: GuestStack, *, notes: str = "write", thread: str = "post",
                tool: bool = True, secret: bool = True, login: bool = False,
                label: str = "Partner", delegated: bool = False) -> tuple[Any, str, Any]:
    """Owner shares a space: notes under Shared/, the thread, one tool, one secret."""
    svc = stack.spaces
    space = await svc.create_space("Project X", description="Planning for project X.",
                                   conventions="Write in English.")
    await svc.add_item(space.id, "notes", "Shared/")
    entry = await stack.services.catalog.get("tb__lookup")
    grants: tuple[ToolGrant, ...] = ()
    secrets: tuple[SecretGrant, ...] = ()
    if tool:
        await svc.add_item(space.id, "tool", "tb__lookup")
        await svc.add_item(space.id, "tool", "tb__send_message")
        send = await stack.services.catalog.get("tb__send_message")
        grants = (ToolGrant("tb__lookup", entry.def_hash),
                  ToolGrant("tb__send_message", send.def_hash, delegated=delegated))
    if secret:
        await svc.add_item(space.id, "secret", "svc")
        secrets = (SecretGrant("svc", "tb__lookup"),)
    perms = LinkPerms(notes=notes, thread=thread, tools=grants, secrets=secrets)  # type: ignore[arg-type]
    link, token = await svc.create_link(
        space.id, label=label, perms=perms, require_login=login,
        delegation_approval="test-passkey-approval" if delegated else None)
    return space, token, link

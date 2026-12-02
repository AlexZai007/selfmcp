"""Front test stack: real WS3 catalog (in memory) + tiering + front, fake dispatcher/outbox."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from selfmcp_core.contracts import Principal, ToolDef
from selfmcp_core.events import LocalEventBus
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import (
    AutoOutbox,
    FakeCallLog,
    FakeDispatcher,
    StaticProfile,
    StaticToolProvider,
    principal,
)
from selfmcp_server.app import create_app
from selfmcp_server.catalog.memory import MemoryCatalogStore
from selfmcp_server.mcp_front.testing import TokenMapVerifier

FRONT_MODULES = ["selfmcp_server.tiering", "selfmcp_server.mcp_front"]


def media_tools() -> list[ToolDef]:
    return [
        ToolDef("veo_create", "Create a short sequence from a text prompt with the Veo "
                "generative model.",
                {"type": "object", "properties": {
                    "prompt": {"type": "string"},
                    "duration_s": {"type": "integer", "minimum": 1, "maximum": 8},
                    "model": {"type": "string", "enum": ["veo-3", "veo-3-fast"]}},
                 "required": ["prompt"]}, effect="write", long_running=True),
        ToolDef("imagen_run", "Run the Imagen model on a prompt.",
                {"type": "object", "properties": {"prompt": {"type": "string"}},
                 "required": ["prompt"]}, effect="write"),
    ]


def notes_tools() -> list[ToolDef]:
    return [ToolDef("notes_search", "Search the owner's notes.",
                    {"type": "object", "properties": {"query": {"type": "string"}},
                     "required": ["query"]}, effect="read"),
            ToolDef("notes_read", "Read one note by path.",
                    {"type": "object", "properties": {"path": {"type": "string"}},
                     "required": ["path"]}, effect="read")]


def tg_tools() -> list[ToolDef]:
    return [ToolDef("send_message", "Send a Telegram message to a chat.",
                    {"type": "object", "properties": {
                        "chat": {"type": "string"}, "text": {"type": "string"}},
                     "required": ["chat", "text"]})]


@dataclass
class Stack:
    app: Any
    store: MemoryCatalogStore
    bus: LocalEventBus
    dispatcher: FakeDispatcher
    outbox: AutoOutbox
    calllog: FakeCallLog
    providers: dict[str, StaticToolProvider]
    compact: Principal
    full: Principal
    web: Principal
    tokens: dict[str, Principal]

    async def sync(self) -> None:
        for ns, p in self.providers.items():
            await self.store.sync_upstream(p.id, ns, await p.list_tools())


def build_stack(settings: Settings, **overrides: Any) -> Stack:
    bus = LocalEventBus()
    store = MemoryCatalogStore(events=lambda: bus)
    providers = {"media": StaticToolProvider("media", media_tools(), kind="remote"),
                 "notes": StaticToolProvider("notes", notes_tools()),
                 "tg": StaticToolProvider("tg", tg_tools(), kind="remote")}
    outbox = AutoOutbox()
    dispatcher = FakeDispatcher(store, providers=list(providers.values()),  # type: ignore[arg-type]
                                outbox=outbox)
    calllog = FakeCallLog()
    compact = principal(family="codex", mode="compact", label="codex-test")
    full = principal(family="claude-code", mode="full", label="cc-test")
    web = principal(family="claude-web", mode="compact", label="web-test")
    tokens = {"tok-compact": compact, "tok-full": full, "tok-web": web}
    profile = StaticProfile("Fixture owner. Likes short answers. Lives in example city.",
                            [("weekly-review", "when the owner asks for a weekly review")])
    services: dict[str, Any] = {
        "events": bus, "catalog": store, "dispatcher": dispatcher, "outbox": outbox,
        "calllog": calllog, "profile": profile, "token_verifier": TokenMapVerifier(tokens)}
    services.update(overrides)
    app = create_app(settings, modules=FRONT_MODULES, services=services)
    return Stack(app, store, bus, dispatcher, outbox, calllog, providers, compact, full, web,
                 tokens)


@pytest.fixture
async def stack(settings: Settings) -> Stack:
    s = build_stack(settings)
    await s.sync()
    return s

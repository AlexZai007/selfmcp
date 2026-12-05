"""G10: owner rules stay invisible to guests; a single shared note is searched on its own."""

from __future__ import annotations

from typing import Any

import pytest

from selfmcp_core.contracts.spaces import LinkPerms
from selfmcp_server.guest_front.server import GuestFrontServer
from selfmcp_server.mcp_front.testing import client

from .conftest import GuestStack, share

pytestmark = pytest.mark.m7


def _text(r: Any) -> str:
    return "".join(getattr(b, "text", "") for b in r.content)


def _root(stack: GuestStack) -> Any:
    notes = GuestFrontServer(lambda: stack.services, public_url="x").notes()
    assert notes is not None
    return notes.svc.root


async def test_denied_write_inside_the_space_answers_like_a_missing_note(
        gstack: GuestStack) -> None:
    _space, token, _link = await share(gstack)
    root = _root(gstack)
    (root / "Shared" / "Private").mkdir(parents=True, exist_ok=True)
    (root / ".selfmcp").mkdir(exist_ok=True)
    (root / ".selfmcp" / "permissions.yaml").write_text(
        "version: 2\ndefault: {read: all, write: none}\nrules:\n"
        '  - {path: "Shared/Private/", read: none, write: none}\n', encoding="utf-8")
    async with client(f"{gstack.base}/s/{token}", None) as c:
        hidden = await c.call_tool("notes_write", {"path": "Shared/Private/new.md",
                                                   "content": "x"})
        missing = await c.call_tool("notes_read", {"path": "Shared/Private/new.md"})
        outside = await c.call_tool("notes_write", {"path": "Elsewhere/new.md",
                                                    "content": "x"})
    for r in (hidden, missing, outside):
        assert r.is_error and r.structured_content["error"] == "not_found", _text(r)
    assert "permission" not in _text(hidden)
    assert not (root / "Shared" / "Private" / "new.md").exists()


async def test_single_note_share_searches_only_that_note(gstack: GuestStack) -> None:
    root = _root(gstack)
    (root / "Team").mkdir(parents=True, exist_ok=True)
    (root / "Team" / "one.md").write_text("# One\nzebra crossing plan\n", encoding="utf-8")
    for i in range(30):  # many sibling hits that a folder query would rank first
        (root / "Team" / f"other{i}.md").write_text("zebra zebra zebra private\n",
                                                    encoding="utf-8")
    svc = gstack.spaces
    space = await svc.create_space("Solo")
    await svc.add_item(space.id, "notes", "Team/one.md")
    _link, token = await svc.create_link(space.id, label="Solo",
                                         perms=LinkPerms(notes="read"))
    async with client(f"{gstack.base}/s/{token}", None) as c:
        r = await c.call_tool("notes_search", {"query": "zebra"})
        assert [h["path"] for h in r.structured_content["hits"]] == ["Team/one.md"]
        assert "private" not in _text(r)
        r = await c.call_tool("notes_search", {"query": "giraffe"})
        assert r.structured_content["hits"] == []

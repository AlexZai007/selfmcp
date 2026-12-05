"""G18 on the guest write path (ADR 0091): a guest note is marked before it is written, so
it never exists unmarked; without a working provenance store nothing is written."""

from __future__ import annotations

from typing import Any

import pytest

from selfmcp_server.guest_front.server import GuestFrontServer
from selfmcp_server.mcp_front.testing import client

from .conftest import GuestStack, share

pytestmark = pytest.mark.m7


def _text(r: Any) -> str:
    return "".join(getattr(b, "text", "") for b in r.content)


def _note_exists(stack: GuestStack, rel: str) -> bool:
    notes = GuestFrontServer(lambda: stack.services, public_url="x").notes()
    assert notes is not None
    return notes.svc._fs(rel).exists()


async def test_guest_write_is_marked_before_it_lands(gstack: GuestStack) -> None:
    _space, token, _link = await share(gstack)
    prov = gstack.services.spaces.provenance
    seen: list[tuple[str, bool]] = []
    real = prov.mark

    async def spy(path: str, space_id: Any, principal_id: str, commit: str) -> None:
        seen.append((commit, _note_exists(gstack, path)))
        await real(path, space_id, principal_id, commit)

    prov.mark = spy
    async with client(f"{gstack.base}/s/{token}", None) as c:
        r = await c.call_tool("notes_write", {"path": "Shared/a.md", "content": "hi\n"})
        assert not r.is_error, _text(r)
    commit = r.structured_content["note_commit"]
    assert seen == [("pending", False), (commit, True)]  # marked first, then the commit id
    assert (await prov.lookup(["Shared/a.md"]))["Shared/a.md"].principal_id.startswith(
        "guest:")


async def test_no_provenance_no_guest_write(gstack: GuestStack) -> None:
    _space, token, _link = await share(gstack)
    prov = gstack.services.spaces.provenance

    async def down(*_a: Any) -> None:
        raise RuntimeError("database blip")

    prov.mark = down
    async with client(f"{gstack.base}/s/{token}", None) as c:
        r = await c.call_tool("notes_write", {"path": "Shared/b.md", "content": "hi\n"})
        assert r.is_error
    assert not _note_exists(gstack, "Shared/b.md")

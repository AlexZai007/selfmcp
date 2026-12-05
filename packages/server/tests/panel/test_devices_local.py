"""Devices screen: each device's local MCPs and "move to the server" (ADR 0085). The
move goes through the normal paste -> review path; nothing is installed without the
review screen's own confirmation."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from selfmcp_server.devices.local_entries import LocalEntryStore

from .conftest import Env, flash_of

pytestmark = [pytest.mark.panel]


async def _laptop(owner: Env, tmp_path: Path) -> Any:
    owner.deps.local_entries = LocalEntryStore.for_data_dir(tmp_path / "data")
    dev = await owner.devices.add(principal_id="owner", name="QzLaptop", kind="computer",
                                  os="macos", approved_by="wizard")
    await owner.devices.report_facts(
        dev.id, {"os": "macos", "local_mcps": ["browser", "blender", "screen-helper"]},
        source="installer")
    owner.deps.local_entries.put(dev.id, {
        "browser": {"command": "npx",
                    "args": ["-y", "@playwright/mcp@latest", "--browser", "chrome"],
                    "env": ["DISPLAY"]},
        "blender": {"fixed": True}})
    return dev


async def test_lists_local_tools_with_the_right_action(owner: Env, tmp_path: Path) -> None:
    dev = await _laptop(owner, tmp_path)
    text = (await owner.get(f"/panel/devices/{dev.id}")).text
    assert "Tools that run on this computer" in text
    assert f"/panel/devices/{dev.id}/local/browser/move" in text
    assert f"/panel/devices/{dev.id}/local/blender/move" not in text
    assert "stays here: it cannot run on a server" in text  # blender
    assert "was not reported" in text  # screen-helper: no entry sent


async def test_move_makes_a_server_draft_for_review(owner: Env, tmp_path: Path) -> None:
    dev = await _laptop(owner, tmp_path)
    r = await owner.post(f"/panel/devices/{dev.id}/local/browser/move")
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/panel/connect/review/d_"), loc
    draft = await owner.mod.review.drafts.get(loc.rsplit("/", 1)[1])
    assert draft.outcome == "draft" and draft.status == "pending"
    assert draft.manifest["source"]["identifier"] == "@playwright/mcp"
    assert not await owner.mod.registry.instances()  # nothing installed yet
    page = await owner.get(loc)
    assert page.status_code == 200


async def test_move_refusals(owner: Env, tmp_path: Path) -> None:
    dev = await _laptop(owner, tmp_path)
    assert flash_of(await owner.post(f"/panel/devices/{dev.id}/local/blender/move")) \
        == "local_stays"
    assert flash_of(await owner.post(f"/panel/devices/{dev.id}/local/screen-helper/move")) \
        == "local_gone"
    assert flash_of(await owner.post(f"/panel/devices/{dev.id}/local/nothere/move")) \
        == "local_gone"
    assert flash_of(await owner.post(f"/panel/devices/{uuid.uuid4()}/local/browser/move")) \
        == "local_gone"
    assert flash_of(await owner.post(f"/panel/devices/{dev.id}/local/you-are-owner/move")) \
        == "local_gone"
    await owner.devices.revoke(dev.id)
    assert flash_of(await owner.post(f"/panel/devices/{dev.id}/local/browser/move")) \
        == "local_gone"


async def test_move_needs_csrf_and_a_session(env: Env, tmp_path: Path) -> None:
    dev = await _laptop(env, tmp_path)
    r = await env.post(f"/panel/devices/{dev.id}/local/browser/move", csrf="0" * 64)
    assert r.status_code in (303, 401, 403)
    assert not await env.mod.review.drafts.all()


async def test_second_move_reuses_the_open_draft(owner: Env, tmp_path: Path) -> None:
    """No second draft while the first waits; the row links to it. A rejected draft
    lets the owner move it again."""
    dev = await _laptop(owner, tmp_path)
    first = (await owner.post(f"/panel/devices/{dev.id}/local/browser/move")
             ).headers["location"]
    text = (await owner.get(f"/panel/devices/{dev.id}")).text
    assert "moved: waiting for your review" in text and first in text
    assert f"/panel/devices/{dev.id}/local/browser/move" not in text
    again = await owner.post(f"/panel/devices/{dev.id}/local/browser/move")
    assert again.headers["location"] == first
    assert len(await owner.mod.review.drafts.all()) == 1
    await owner.mod.review.reject(first.rsplit("/", 1)[1])
    assert f"/panel/devices/{dev.id}/local/browser/move" in (
        await owner.get(f"/panel/devices/{dev.id}")).text
    third = (await owner.post(f"/panel/devices/{dev.id}/local/browser/move")
             ).headers["location"]
    assert third != first and third.startswith("/panel/connect/review/d_")


async def test_revoking_a_device_drops_its_local_entries(owner: Env, tmp_path: Path) -> None:
    dev = await _laptop(owner, tmp_path)
    await owner.post(f"/panel/devices/{dev.id}/local/browser/move")
    store = owner.deps.local_entries
    assert store.get(dev.id) and store.moved(dev.id)
    assert flash_of(await owner.post(f"/panel/devices/{dev.id}/revoke")) == "device_revoked"
    assert store.get(dev.id) == {} and store.moved(dev.id) == {}


async def test_connect_paste_keeps_the_owner_s_last_word(owner: Env) -> None:
    """A pasted browser MCP is suggested to stay on the computer, with the reason; the
    owner can still put it on the server, through the normal review."""
    r = await owner.post("/panel/connect/paste", {"text": "npx @playwright/mcp"})
    assert r.status_code == 200
    assert "Suggested: keep it on your computer" in r.text and "playwright" in r.text
    assert "Put it on the server anyway" in r.text
    r = await owner.post("/panel/connect/paste", {"text": "npx @playwright/mcp",
                                                  "to_server": "1"})
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/panel/connect/review/d_"), loc
    draft = await owner.mod.review.drafts.get(loc.rsplit("/", 1)[1])
    assert draft.outcome == "draft"
    assert draft.manifest["source"]["identifier"] == "@playwright/mcp"
    assert not await owner.mod.registry.instances()  # the review still decides
    # what cannot run on a server stays local even when asked
    r = await owner.post("/panel/connect/paste", {
        "text": '{"mcpServers":{"pw":{"command":"npx","args":["@playwright/mcp",'
                '"--user-data-dir=/home/someone/pw"]}}}', "to_server": "1"})
    assert r.status_code == 200 and "It cannot run on the server" in r.text

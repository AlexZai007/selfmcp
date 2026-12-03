"""Skills + profile over real MCP HTTP (both eras): prompts ``/self:<name>`` and
``/self:profile``, resource ``self://profile`` and ``skill://`` files, the Skills extension
(``skills/list``, ``skills/get``, capability), ``get_skill`` and ``overview`` hiding per
device, ``prompts_changed`` on a new skill."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import anyio
import mcp_types as types
import pytest
from pydantic import TypeAdapter

from selfmcp_core.contracts import Principal
from selfmcp_core.contracts.devices import DeviceView
from selfmcp_core.events import LocalEventBus
from selfmcp_core.settings import Settings
from selfmcp_core.testing.device_fakes import FakeDeviceRegistry
from selfmcp_core.testing.fakes import AutoOutbox, FakeCallLog, FakeDispatcher, principal
from selfmcp_server.app import create_app
from selfmcp_server.catalog.memory import MemoryCatalogStore
from selfmcp_server.mcp_front.testing import TokenMapVerifier, client, serve

from .conftest import seed_scenarios, write_skill

pytestmark = [pytest.mark.m4, pytest.mark.skills, pytest.mark.timeout(60)]

MODULES = ["selfmcp_server.tiering", "selfmcp_server.modules.skills",
           "selfmcp_server.modules.profile", "selfmcp_server.mcp_front"]
PROFILE = "# Owner\n\n## Summary\nFixture owner, prefers short answers.\n\n## Work\nDetails.\n"


@dataclass
class Front:
    url: str
    app: Any
    tokens: dict[str, Principal]
    mac: DeviceView
    linux: DeviceView


@pytest.fixture
async def front(settings: Settings,
                devices: tuple[FakeDeviceRegistry, DeviceView, DeviceView, DeviceView]
                ) -> AsyncIterator[Front]:
    reg, mac, linux, _ = devices
    seed_scenarios(settings.data_dir / "skills")
    (settings.data_dir / "profile").mkdir(parents=True)
    (settings.data_dir / "profile" / "PROFILE.md").write_text(PROFILE, encoding="utf-8")
    bus = LocalEventBus()
    store = MemoryCatalogStore(events=lambda: bus)
    outbox = AutoOutbox()
    tokens = {
        "on-mac": principal(family="claude-code", device_id=mac.id),
        "on-linux": principal(family="codex", device_id=linux.id, mode="full"),
        "guest": principal(kind="guest"),
        "git-only": principal(scopes=frozenset({"git"})),
        "read-only": principal(scopes=frozenset({"notes:read", "tools:read"})),
    }
    app = create_app(settings, modules=MODULES, services={
        "events": bus, "catalog": store, "outbox": outbox, "calllog": FakeCallLog(),
        "dispatcher": FakeDispatcher(store, providers=[], outbox=outbox),  # type: ignore[arg-type]
        "devices": reg, "token_verifier": TokenMapVerifier(tokens)})
    async with serve(app) as url:
        yield Front(url, app, tokens, mac, linux)


def _req(method: str, params: dict[str, Any]) -> Any:
    return types.Request[dict[str, Any], str](method=method, params=params)  # type: ignore[type-var]


async def _ext(c: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
    return await c.session.send_request(_req(method, params), TypeAdapter(dict[str, Any]))  # type: ignore[no-any-return]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_prompts_and_profile_resource(front: Front, mode: str) -> None:
    async with client(front.url, "on-linux", mode=mode) as c:
        names = [p.name for p in (await c.list_prompts()).prompts]
        # safari-tabs and win-only are opted in to hiding and do not apply on linux
        assert names == ["profile", "mac-cleanup", "weekly-review"]
        got = await c.get_prompt("profile")
        text = got.messages[0].content.text  # type: ignore[union-attr]
        assert "## Work\nDetails." in text  # the full profile, not only the summary
        got = await c.get_prompt("safari-tabs")  # by name: hidden skills still load
        text = got.messages[0].content.text  # type: ignore[union-attr]
        assert text.startswith("This skill expects: safari")

        uris = [str(r.uri) for r in (await c.list_resources()).resources]
        assert uris[:2] == ["self://catalog", "self://profile"]
        assert "skill://weekly-review/SKILL.md" in uris
        assert "skill://safari-tabs/SKILL.md" not in uris
        res = await c.read_resource("self://profile")
        assert res.contents[0].text == PROFILE  # type: ignore[union-attr]
        res = await c.read_resource("skill://weekly-review/references/checklist.md")
        assert res.contents[0].text.startswith("# Checklist")  # type: ignore[union-attr]
        with pytest.raises(Exception, match="unknown"):
            await c.read_resource("skill://weekly-review/../../profile/PROFILE.md")


async def test_skills_extension_methods(front: Front) -> None:
    async with client(front.url, "on-mac") as c:
        caps = c.server_capabilities
        assert caps is not None and "io.modelcontextprotocol/skills" in (caps.extensions or {})
        listed = await _ext(c, "skills/list", {})
        assert listed["resultType"] == "complete" and listed["cacheScope"] == "private"
        uris = [s["uri"] for s in listed["skills"]]
        assert uris == ["skill://mac-cleanup/SKILL.md", "skill://safari-tabs/SKILL.md",
                        "skill://weekly-review/SKILL.md"]
        wr = listed["skills"][2]
        assert wr["frontmatter"]["name"] == "weekly-review"
        assert [r["uri"] for r in wr["resources"]] == [
            "skill://weekly-review/SKILL.md", "skill://weekly-review/references/checklist.md"]
        got = await _ext(c, "skills/get", {"uri": "skill://win-only/SKILL.md"})
        assert got["skill"]["frontmatter"]["name"] == "win-only"  # unlisted, still served
        with pytest.raises(Exception, match="unknown skill"):
            await _ext(c, "skills/get", {"uri": "skill://nope/SKILL.md"})


async def test_get_skill_and_overview_per_device(front: Front) -> None:
    async with client(front.url, "on-linux") as c:
        r = await c.call_tool("get_skill", {"name": "safari-tabs"})
        text = r.content[0].text  # type: ignore[union-attr]
        assert not r.is_error and text.startswith("This skill expects: safari")
        assert "Use browser-control to list tabs." in text
        instr = c.instructions or ""  # hide-when-not-applicable applies here too
        assert "Fixture owner, prefers short answers." in instr
        assert "- weekly-review:" in instr and "- mac-cleanup:" in instr
        assert "safari-tabs" not in instr and "win-only" not in instr
        r = await c.call_tool("overview", {})
        text = r.content[0].text  # type: ignore[union-attr]
        assert "Fixture owner, prefers short answers." in text
        assert "- mac-cleanup:" in text and "not for this device" in text
        assert "safari-tabs" not in text and "win-only" not in text
        r = await c.call_tool("get_skill", {"name": "missing"})
        assert r.is_error and "Skills: mac-cleanup, safari-tabs, weekly-review, win-only" in \
            r.content[0].text  # type: ignore[union-attr]
    async with client(front.url, "on-mac") as c:
        r = await c.call_tool("overview", {})
        text = r.content[0].text  # type: ignore[union-attr]
        assert "- safari-tabs:" in text and "win-only" not in text
        assert "- safari-tabs:" in (c.instructions or "")


async def test_guest_sees_no_owner_skills_or_profile(front: Front) -> None:
    async with client(front.url, "guest") as c:
        assert (await c.list_prompts()).prompts == []
        uris = [str(r.uri) for r in (await c.list_resources()).resources]
        assert "self://profile" not in uris and not any(u.startswith("skill://") for u in uris)
        with pytest.raises(Exception, match="unknown"):
            await c.read_resource("self://profile")
        assert (await _ext(c, "skills/list", {}))["skills"] == []


async def test_new_skill_reaches_clients_as_prompts_changed(front: Front,
                                                           settings: Settings) -> None:
    from selfmcp_server.modules.skills import get_store

    store = get_store(front.app.state.ctx)
    assert store is not None
    async with client(front.url, "on-mac") as c, c.listen(prompts_list_changed=True) as sub:
        write_skill(settings.data_dir / "skills", "fresh", "name: fresh\ndescription: New.")
        await store.refresh(force=True)
        with anyio.fail_after(3):
            async for _ in sub:
                break
        names = [p.name for p in (await c.list_prompts()).prompts]
        assert "fresh" in names



async def test_scope_rules_for_skills(front: Front) -> None:
    """A git-only token (meant for /git/notes.git) reads no skills or profile even if it
    reaches /mcp; a Read-only connection reads them."""
    async with client(front.url, "git-only") as c:
        instr = c.instructions or ""
        assert "Fixture owner" not in instr and "weekly-review" not in instr
        assert (await c.list_prompts()).prompts == []
        r = await c.call_tool("get_skill", {"name": "weekly-review"})
        assert r.is_error
        r = await c.call_tool("overview", {})
        text = r.content[0].text  # type: ignore[union-attr]
        assert "weekly-review" not in text and "Fixture owner" not in text
    async with client(front.url, "read-only") as c:
        assert "weekly-review" in [p.name for p in (await c.list_prompts()).prompts]
        r = await c.call_tool("get_skill", {"name": "weekly-review"})
        assert not r.is_error

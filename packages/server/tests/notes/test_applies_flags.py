"""Per-hit applicability on notes_search / notes_read (ARCH §5.5, §8.5; WS-C5 front
wiring, ADR 0031): flagged for the calling device, ranked lower, never hidden."""

from __future__ import annotations

import pytest

from selfmcp_core.testing.device_fakes import device_view
from selfmcp_core.testing.fakes import call_context
from selfmcp_server.modules.notes.provider import NotesProvider
from selfmcp_server.modules.notes.service import applies_fields, front_matter

pytestmark = [pytest.mark.m2a, pytest.mark.devices]

SAFARI = "---\nrequires: [safari]\n---\n# Bookmarks setup\nopen the bookmarks menu\n"
WORK = "---\napplies_to: [device:work-laptop]\n---\n# Bookmarks at work\nbookmarks steps\n"
PLAIN = "# Bookmarks plain\nbookmarks without front matter\n"


async def _seed(svc, ctx) -> None:
    await svc.write(ctx, "AI/safari.md", SAFARI, "create")
    await svc.write(ctx, "AI/work.md", WORK, "create")
    await svc.write(ctx, "AI/plain.md", PLAIN, "create")


async def test_search_flags_and_ranks_but_never_hides(svc, ctx) -> None:
    await _seed(svc, ctx)
    no_safari = device_view("home-mac", facts={"apps": ["chrome"]})
    out = await svc.search(ctx.principal, "bookmarks", device=no_safari,
                           device_ids={"home-mac": str(no_safari.id)})
    by_path = {h["path"]: h for h in out["hits"]}
    assert set(by_path) == {"AI/safari.md", "AI/work.md", "AI/plain.md"}  # nothing hidden
    assert by_path["AI/safari.md"]["applies"] is False
    assert by_path["AI/safari.md"]["missing"] == ["safari"]
    assert by_path["AI/work.md"]["applies"] is None  # work-laptop not resolved -> unknown
    assert "applies" not in by_path["AI/plain.md"]
    assert out["hits"][-1]["path"] == "AI/safari.md"  # non-applying ranked last

    has_safari = device_view("work-laptop", facts={"apps": ["safari"]})
    out = await svc.search(ctx.principal, "bookmarks", device=has_safari,
                           device_ids={"work-laptop": str(has_safari.id)})
    by_path = {h["path"]: h for h in out["hits"]}
    assert by_path["AI/safari.md"]["applies"] is True
    assert by_path["AI/work.md"]["applies"] is True


async def test_read_carries_the_flag(svc, ctx) -> None:
    await _seed(svc, ctx)
    d = device_view("home-mac", facts={"apps": ["chrome"]})
    r = await svc.read(ctx.principal, "AI/safari.md", device=d)
    assert r["applies"] is False and r["missing"] == ["safari"]
    assert "applies" not in await svc.read(ctx.principal, "AI/plain.md", device=d)
    assert (await svc.read(ctx.principal, "AI/safari.md"))["applies"] is None  # no device


async def test_provider_uses_the_call_device_and_renders_the_flag(svc, owner) -> None:
    d = device_view("home-mac", facts={"apps": ["chrome"]}, device_id=None)
    from dataclasses import replace

    p = replace(owner, device_id=d.id)
    ctx = call_context(p, call_id="c_dev", device=d)
    await _seed(svc, ctx)
    prov = NotesProvider(svc)
    r = await prov.call("notes_search", {"query": "bookmarks"}, ctx)
    assert "AI/safari.md # Bookmarks setup (not on this device: missing safari)" in \
        r.content[0]["text"]
    r = await prov.call("notes_read", {"path": "AI/safari.md"}, ctx)
    assert r.structured["applies"] is False
    assert "(not on this device: missing safari)" in r.content[0]["text"].splitlines()[0]


def test_front_matter_parsing_is_bounded_and_safe() -> None:
    assert front_matter("# no front matter") is None
    assert front_matter("---\n: [\n---\n") is None
    assert front_matter("---\n- a list\n---\n") is None
    assert front_matter("---\nrequires: [x]\n---\nbody") == {"requires": ["x"]}
    assert front_matter("---\nrequires: [x]\n" + "y" * 10_000 + "\n---\n") is None
    assert applies_fields("---\nrequires: 5\n---\n", None) == {}  # bad spec: no flag

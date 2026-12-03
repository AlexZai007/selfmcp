"""DiskSkillStore + DiskProfileStore + the pure surfaces (ARCH §9, ADR 0004, ADR 0050 #8):
loading and validation, manifests, the one hiding rule on every surface, ``get_skill``
always readable with the applicability line first, profile summary/full."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path

import pytest

from selfmcp_core.contracts.devices import DeviceView
from selfmcp_core.contracts.skills import SkillInvalid
from selfmcp_core.testing.device_fakes import FakeDeviceRegistry
from selfmcp_server.devices.applies import Applicability
from selfmcp_server.modules.profile import DiskProfileStore
from selfmcp_server.modules.skills import DiskSkillStore, surfaces
from selfmcp_server.modules.skills.store import default_trigger

from .conftest import seed_scenarios, write_skill

pytestmark = [pytest.mark.m4, pytest.mark.skills]

Devs = tuple[FakeDeviceRegistry, DeviceView, DeviceView, DeviceView]


def make_store(root: Path, reg: FakeDeviceRegistry | None = None,
               events: list[str] | None = None) -> DiskSkillStore:
    async def names() -> Mapping[str, str]:
        return {d.name: str(d.id) for d in await reg.list("owner")} if reg else {}

    async def publish() -> None:
        if events is not None:
            events.append("prompts_changed")

    return DiskSkillStore(root, Applicability(), device_ids=names, publish=publish,
                          min_rescan_s=0)


async def test_loads_valid_skills_and_reports_invalid_ones(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "ok", "name: ok\ndescription: Fine skill. Second sentence.")
    write_skill(root, "wrong-name", "name: other\ndescription: x")
    write_skill(root, "profile", "name: profile\ndescription: reserved")
    write_skill(root, "no-desc", "name: no-desc")
    write_skill(root, "Upper", "name: Upper\ndescription: x")
    (root / "no-fm").mkdir()
    (root / "no-fm" / "SKILL.md").write_text("just text\n", encoding="utf-8")
    write_skill(root, "bad-hide", "name: bad-hide\ndescription: x\n"
                "hide_when_not_applicable: maybe")
    store = make_store(root)
    names = [s.name for s in await store.list()]
    assert names == ["ok"]
    assert set(store.problems()) == {"wrong-name", "profile", "no-desc", "Upper", "no-fm",
                                     "bad-hide"}
    ok = (await store.get("ok"))
    assert ok is not None and ok.skill.trigger == "Fine skill." and ok.body == "Do the steps.\n"
    assert await store.get("missing") is None


def test_default_trigger_is_one_short_line() -> None:
    assert default_trigger("Short. Next.") == "Short."
    long = default_trigger("word " * 100)
    assert len(long) <= 160 and "\n" not in long


async def test_manifest_digests_and_file_reads(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "s", "name: s\ndescription: d", files={
        "references/a.md": "# A\n", "bin/data.bin": b"\x00\x01", ".hidden": "no"})
    (root / "s" / "link.md").symlink_to(root / "s" / "references" / "a.md")
    store = make_store(root)
    loaded = await store.loaded("s")
    assert loaded is not None
    assert [f.path for f in loaded.files] == ["SKILL.md", "bin/data.bin", "references/a.md"]
    raw = (root / "s" / "SKILL.md").read_bytes()
    assert loaded.files[0].sha256 == hashlib.sha256(raw).hexdigest()
    assert loaded.files[0].size == len(raw)
    assert await store.read_file("s", "references/a.md") == b"# A\n"
    for bad in (".hidden", "link.md", "../s/SKILL.md", "/etc/hosts", "references/../SKILL.md"):
        assert await store.read_file("s", bad) is None, bad
    entry = surfaces.extension_entry(loaded)
    assert entry["uri"] == "skill://s/SKILL.md"
    assert entry["frontmatter"] == {"name": "s", "description": "d"}
    assert entry["resources"][0] == {"uri": "skill://s/SKILL.md",
                                     "digest": f"sha256:{loaded.files[0].sha256}",
                                     "size": len(raw)}
    res = await surfaces.read_skill_resource(store, "skill://s/bin/data.bin")
    assert res is not None and res["blob"] == "AAE="
    res = await surfaces.read_skill_resource(store, "skill://s/SKILL.md")
    assert res is not None and res["text"].encode() == raw  # host digest check passes


async def test_rescan_publishes_prompts_changed(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    events: list[str] = []
    store = make_store(root, events=events)
    assert await store.list() == []
    write_skill(root, "new", "name: new\ndescription: d")
    assert [s.name for s in await store.list()] == ["new"]
    assert events == ["prompts_changed"]
    assert [s.name for s in await store.list()] == ["new"]
    assert events == ["prompts_changed"]  # no change, no event


async def test_write_checks_before_disk(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    store = make_store(root)
    s = await store.write("notes-sync", "---\nname: notes-sync\ndescription: Sync.\n---\nx\n")
    assert s.name == "notes-sync"
    with pytest.raises(SkillInvalid):
        await store.write("overview", "---\nname: overview\ndescription: d\n---\n")
    with pytest.raises(SkillInvalid):
        await store.write("x", "no front matter")
    with pytest.raises(SkillInvalid):
        await store.write("../x", "---\nname: x\ndescription: d\n---\n")
    assert sorted(p.name for p in root.iterdir()) == ["notes-sync"]


async def test_device_names_resolve_to_ids(tmp_path: Path, devices: Devs) -> None:
    reg, mac, _linux, _ = devices
    root = tmp_path / "skills"
    seed_scenarios(root)
    store = make_store(root, reg)
    doc = await store.get("mac-cleanup")
    assert doc is not None and doc.skill.applies.applies_to == (f"device:{mac.id}",)
    await reg.rename(mac.id, "renamed")  # matching is by id: a rename changes nothing
    views = {v.skill.name: v.applicability.status for v in await store.views(mac)}
    assert views["mac-cleanup"] == "applies"


async def test_applicability_scenarios_on_every_surface(tmp_path: Path, devices: Devs) -> None:
    reg, mac, linux, acct = devices
    root = tmp_path / "skills"
    seed_scenarios(root)
    store = make_store(root, reg)

    async def names(device: DeviceView | None, surface: str) -> list[str]:
        return [v.skill.name for v in await surfaces.listed(store, device, surface)]  # type: ignore[arg-type]

    all4 = ["mac-cleanup", "safari-tabs", "weekly-review", "win-only"]
    # mac: everything that applies; win-only definitely does not and is set to hide
    for surface in ("overview", "prompts", "extension", "instructions"):
        assert await names(mac, surface) == ["mac-cleanup", "safari-tabs", "weekly-review"]
    # linux: safari-tabs and win-only hide (opted in); mac-cleanup is flagged, not hidden
    assert await names(linux, "overview") == ["mac-cleanup", "weekly-review"]
    assert await names(linux, "prompts") == ["mac-cleanup", "weekly-review"]
    # unknown never hides: no device, or an account surface without facts
    assert await names(None, "overview") == all4
    assert await names(acct, "extension") == all4
    # get_skill always works, with the applicability line first
    found, text, structured = await surfaces.get_skill(store, "safari-tabs", linux)
    assert found and text.splitlines()[0].startswith("This skill expects: safari")
    assert "is missing: safari" in text.splitlines()[0] and structured["applies"] is False
    assert "Use browser-control" in text
    found, text, _ = await surfaces.get_skill(store, "mac-cleanup", linux)
    assert found and text.startswith("This skill is meant for another device.")
    found, text, _ = await surfaces.get_skill(store, "safari-tabs", acct)
    assert found and "unknown whether this device has them" in text
    found, text, structured = await surfaces.get_skill(store, "weekly-review", mac)
    assert found and text.startswith("Skill weekly-review: Run the owner's weekly review.")
    assert structured["files"] == ["skill://weekly-review/references/checklist.md"]
    found, text, structured = await surfaces.get_skill(store, "nope", mac)
    assert not found and structured["skills"] == all4
    # overview lists carry the specs, so the front can mark "not on this device"
    listed, specs = await surfaces.overview_skills(store, linux)
    assert [n for n, _ in listed] == ["mac-cleanup", "weekly-review"]
    assert specs["mac-cleanup"].applies_to == (f"device:{mac.id}",)
    # prompts/get by name works for a hidden skill too
    prompt = await surfaces.skill_prompt(store, "win-only", mac)
    assert prompt is not None and "meant for another device" in \
        prompt["messages"][0]["content"]["text"]


async def test_profile_store(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "a", "name: a\ndescription: Alpha skill.")
    skills = make_store(root)
    path = tmp_path / "profile" / "PROFILE.md"
    events: list[str] = []

    async def publish() -> None:
        events.append("x")

    p = DiskProfileStore(path, skills=skills, publish=publish)
    assert await p.summary(2000) == "" and (await p.full()).text == ""
    text = "---\nx: 1\n---\n# Me\nintro\n## Summary\nShort me.\n## Work\nlong part\n"
    doc = await p.write(text, actor="owner")
    assert doc.text == text and events == ["x"]
    assert await p.summary(2000) == "Short me."
    assert await p.skills() == [("a", "Alpha skill.")]
    assert await p.skill_spec("a") is not None and await p.skill_spec("zz") is None
    await p.write("second\r\n", actor="owner")
    assert (await p.full()).text == "second\n"
    assert (tmp_path / "profile" / "PROFILE.prev.md").read_text(encoding="utf-8") == text
    with pytest.raises(PermissionError):
        await p.write("x", actor="model")
    long = "line\n" * 1000
    await p.write(long, actor="owner")
    assert len(await p.summary(2000)) <= 2000

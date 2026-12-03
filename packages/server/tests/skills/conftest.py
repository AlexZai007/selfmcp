"""WS-Skills helpers: skill folders on disk, devices with facts."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from selfmcp_core.contracts.devices import DeviceView
from selfmcp_core.testing.device_fakes import FakeDeviceRegistry


def write_skill(root: Path, name: str, front: str, body: str = "Do the steps.\n",
                files: dict[str, str | bytes] | None = None, *, folder: str | None = None
                ) -> Path:
    d = root / (folder or name)
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text("---\n" + textwrap.dedent(front).strip() + "\n---\n" + body,
                                encoding="utf-8")
    for rel, content in (files or {}).items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
    return d


def seed_scenarios(root: Path) -> None:
    """The applicability scenarios (PLAN M4 acceptance "skills applicability scenarios")."""
    write_skill(root, "weekly-review", """
        name: weekly-review
        description: Run the owner's weekly review. Use on Fridays.
        """, "1. Read Journal/.\n2. Summarize.\n",
                files={"references/checklist.md": "# Checklist\n- inbox zero\n"})
    write_skill(root, "safari-tabs", """
        name: safari-tabs
        description: Save open Safari tabs into a note.
        requires: [safari, local_mcp:browser-control]
        hide_when_not_applicable: true
        """, "Use browser-control to list tabs.\n")
    write_skill(root, "mac-cleanup", """
        name: mac-cleanup
        description: Clean the Downloads folder on the work laptop.
        applies_to: [device:work-laptop]
        """, "Move old files to the Trash.\n")
    write_skill(root, "win-only", """
        name: win-only
        description: Windows maintenance steps.
        applies_to: [os:windows]
        hide_when_not_applicable: true
        """, "Run the Windows steps.\n")


@pytest.fixture
async def devices() -> tuple[FakeDeviceRegistry, DeviceView, DeviceView, DeviceView]:
    """(registry, mac with safari + browser-control, plain linux, account surface)."""
    reg = FakeDeviceRegistry()
    mac = await reg.add(principal_id="owner", name="work-laptop", kind="computer", os="macos",
                        approved_by="owner")
    await reg.report_facts(mac.id, {"apps": ["safari"], "local_mcps": ["browser-control"]},
                           source="helper")
    linux = await reg.add(principal_id="owner", name="server-box", kind="computer",
                          os="linux", approved_by="owner")
    await reg.report_facts(linux.id, {"apps": ["chrome"]}, source="helper")
    acct = await reg.add(principal_id="owner", name="claude.ai account",
                         kind="account_surface", approved_by="owner")
    mac_v, linux_v, acct_v = (await reg.get(mac.id), await reg.get(linux.id),
                              await reg.get(acct.id))
    assert mac_v and linux_v and acct_v
    return reg, mac_v, linux_v, acct_v

"""Keep on this computer / move to the server (ADR 0085): the wizard form, the owner's
override both ways, the saved choices, and the value-free device entries."""

from __future__ import annotations

import json
import os
import stat

import pytest
from wsmigrate_fakes import FakeHub, RecordingRunner, repo_catalog

from selfmcp_installer.clients.configs import entry_findings
from selfmcp_installer.contracts.ui import Answers, validate_answers
from selfmcp_installer.migrate.ledger import Ledger
from selfmcp_installer.migrate.placement import (
    CHOICES_FILE,
    FORM_ID,
    choosable,
    load_choices,
    local_entries,
    placement_form,
    read_choices,
    save_choices,
)
from selfmcp_installer.migrate.plan import plan_migration
from selfmcp_installer.migrate.upload import (
    MigrationContext,
    ledger_path,
    migrate_and_register,
)
from selfmcp_installer.testing import FakeWizard, materialize, new_state

pytestmark = pytest.mark.m5


@pytest.fixture(scope="module")
def catalog():
    return repo_catalog()


@pytest.fixture(scope="module")
def fx(tmp_path_factory):
    return materialize("macos", tmp_path_factory.mktemp("macos") / "fx", images=False)


@pytest.fixture(scope="module")
def findings(fx):
    return list(entry_findings(fx.os, fx.env))


@pytest.fixture(scope="module")
def plan(findings, catalog):
    return plan_migration(findings, catalog)


def _field(form, plan, key):
    for i, it in enumerate(choosable(plan)):
        if it.key == key:
            return form.field(f"e{i}")
    raise KeyError(key)


def test_every_user_mcp_gets_a_choice_with_default_and_reason(plan):
    form = placement_form(plan)
    assert form is not None and form.id == FORM_ID and form.layout == "rows"
    keys = {it.key for it in choosable(plan)}
    assert "claude_code/browser" in keys and "claude_code/blender" in keys
    assert "claude_code/memory" in keys
    assert not any("project:" in k for k in keys)  # project entries always stay
    assert not any(it.action == "superseded" for it in choosable(plan))
    browser = _field(form, plan, "claude_code/browser")
    assert browser.default == "device" and not browser.required
    assert "--browser" in (browser.help or "") and "playwright" in (browser.help or "")
    move = next(c for c in browser.choices if c.value == "server")
    assert not move.disabled  # playwright could run headless on the server
    blender = _field(form, plan, "claude_code/blender")
    move = next(c for c in blender.choices if c.value == "server")
    assert blender.default == "device" and move.disabled and "cannot run" in (move.hint or "")
    files = _field(form, plan, "claude_code/local-files")
    assert next(c for c in files.choices if c.value == "server").disabled
    memory = _field(form, plan, "claude_code/memory")
    assert memory.default == "server"
    assert all(not c.disabled for c in memory.choices)


def test_empty_answers_keep_every_suggestion(plan):
    form = placement_form(plan)
    assert form is not None
    got = read_choices(form, validate_answers(form, Answers(FORM_ID, {})), plan)
    assert got["claude_code/browser"] == "device"
    assert got["claude_code/memory"] == "server"


def test_disabled_move_cannot_be_submitted(plan):
    form = placement_form(plan)
    assert form is not None
    name = _field(form, plan, "claude_code/blender").name
    with pytest.raises(ValueError):
        validate_answers(form, Answers(FORM_ID, {name: "server"}))


def test_owner_moves_playwright_and_keeps_a_server_draft(findings, catalog, plan):
    form = placement_form(plan)
    assert form is not None
    ans = Answers(FORM_ID, {_field(form, plan, "claude_code/browser").name: "server",
                            _field(form, plan, "claude_code/memory").name: "device"})
    choices = read_choices(form, validate_answers(form, ans), plan)
    again = plan_migration(findings, catalog, choices)
    browser = again.item("claude_code/browser")
    assert browser.action == "draft" and browser.chosen == "server" and not browser.kept
    assert any(d.manifest["source"].get("identifier") == "@playwright/mcp"
               for d in again.drafts)
    memory = again.item("claude_code/memory")
    assert memory.action == "device_capability" and memory.kept and memory.chosen == "device"
    assert "memory" in again.local_mcps and "browser" not in again.local_mcps
    # the Claude Desktop copy of memory now becomes the draft itself (nothing is lost)
    assert again.item("claude_desktop/memory").action == "draft"
    assert again.public()["items"]  # still serialisable, no values


def test_move_on_a_fixed_entry_is_ignored(findings, catalog):
    again = plan_migration(findings, catalog, {"claude_code/blender": "server",
                                               "claude_code/local-files": "server"})
    assert again.item("claude_code/blender").action == "device_capability"
    assert again.item("claude_code/local-files").action == "device_capability"


def test_choices_file_is_owner_only_and_holds_no_values(tmp_path):
    assert load_choices(tmp_path) is None
    save_choices(tmp_path, {"claude_code/browser": "server", "x/y": "device"})
    p = tmp_path / CHOICES_FILE
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert load_choices(tmp_path) == {"claude_code/browser": "server", "x/y": "device"}
    p.write_text(json.dumps({"choices": {"a": "elsewhere"}}))
    assert load_choices(tmp_path) == {}


def test_local_entries_describe_movable_tools_without_values(fx, findings, plan):
    got = local_entries(plan, findings)
    assert set(got) <= set(plan.local_mcps)
    assert got["browser"]["command"] == "npx"
    assert got["browser"]["args"] == ["-y", "@playwright/mcp@latest", "--browser", "chrome"]
    assert got["blender"] == {"fixed": True}
    assert got["local-files"] == {"fixed": True}  # a local path: never described
    assert got["screen-helper"] == {"fixed": True}
    blob = json.dumps(got)
    for v in fx.values.values():
        assert v not in blob
    assert str(fx.home) not in blob


def test_kept_draft_is_described_with_env_names_only(findings, catalog):
    again = plan_migration(findings, catalog, {"claude_code/web-search": "device",
                                               "claude_code/docs-remote": "device"})
    got = local_entries(again, findings)
    # web-search carries its key in an argument: not described at all (paste it later)
    assert "web-search" not in got
    # docs-remote carries a credential in its URL query: not described either
    assert "docs-remote" not in got
    assert "web-search" in again.local_mcps and "docs-remote" in again.local_mcps


async def test_migration_sends_entries_after_registering(tmp_path, findings, plan):
    hub = FakeHub()
    state = new_state("macos")
    ctx = MigrationContext(hub, hub.login(),
                           Ledger(ledger_path(tmp_path), str(state.install_id)),
                           RecordingRunner(), shell="zsh")
    ui = FakeWizard(answers={"upload.device": {"name": "work-laptop"}})
    await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    (dev_id,) = hub.devices
    assert hub.local_entries[dev_id]["browser"]["args"][-1] == "chrome"
    assert any("can be moved to the server" in ln for ln in ui.lines)


def test_form_asks_only_about_entries_without_a_saved_choice(plan):
    keys = [it.key for it in choosable(plan)]
    known = set(keys) - {"claude_code/browser"}
    form = placement_form(plan, skip=known)
    assert form is not None and len(form.fields) == 1
    assert "browser" in form.fields[0].label
    got = read_choices(form, validate_answers(form, Answers(FORM_ID, {"e0": "server"})),
                       plan, skip=known)
    assert got == {"claude_code/browser": "server"}
    assert placement_form(plan, skip=set(keys)) is None


class _Rt:
    """The slice of ``upload.runtime.Runtime`` that ``ask_placement`` uses."""

    def __init__(self, selfmcp_dir, findings, catalog):  # type: ignore[no-untyped-def]
        from types import SimpleNamespace
        self.selfmcp_dir, self.catalog = selfmcp_dir, catalog
        self._scan = SimpleNamespace(findings=findings)
        self.forgotten = 0

    def scan(self, _os):  # type: ignore[no-untyped-def]
        return self._scan

    def forget_plan(self) -> None:
        self.forgotten += 1

    def plan(self, _os):  # type: ignore[no-untyped-def]
        return plan_migration(self._scan.findings, self.catalog,
                              load_choices(self.selfmcp_dir))


async def test_a_new_mcp_after_the_first_answer_is_asked_about(tmp_path, findings, catalog,
                                                               plan):
    """A resumed install or a reinstall asks only about MCPs added since (saved answers
    are kept), and nothing at all when every MCP is answered."""
    from selfmcp_installer.upload.phase_set import ask_placement

    keys = [it.key for it in choosable(plan)]
    saved = {k: "device" for k in keys if k != "claude_code/memory"}
    saved["claude_code/browser"] = "server"
    save_choices(tmp_path, saved)
    rt = _Rt(tmp_path, findings, catalog)
    ui = FakeWizard(answers={FORM_ID: {"e0": "device"}})
    await ask_placement(rt, new_state("macos"), ui)  # type: ignore[arg-type]
    assert [len(f.fields) for f in ui.asked] == [1]
    assert "memory" in ui.asked[0].fields[0].label
    got = load_choices(tmp_path)
    assert got is not None and got["claude_code/memory"] == "device"
    assert got["claude_code/browser"] == "server"  # the earlier answer is kept
    again = FakeWizard()
    await ask_placement(rt, new_state("macos"), again)  # type: ignore[arg-type]
    assert again.asked == []


async def test_an_empty_set_is_sent_to_clear_old_entries(tmp_path, catalog):
    """Nothing kept on this computer any more: the server still hears "nothing here", so
    entries an earlier install sent do not linger."""
    hub = FakeHub()
    state = new_state("macos")
    ctx = MigrationContext(hub, hub.login(),
                           Ledger(ledger_path(tmp_path), str(state.install_id)),
                           RecordingRunner(), shell="zsh")
    ui = FakeWizard(answers={"upload.device": {"name": "work-laptop"}})
    await migrate_and_register(state, ui, plan=plan_migration([], catalog), findings=[],
                               ctx=ctx)
    (dev_id,) = hub.devices
    assert hub.local_entries[dev_id] == {}
    assert not any("can be moved to the server" in ln for ln in ui.lines)

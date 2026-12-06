"""Screens from the first real install's review (2026-12-06): the file tree on the scan
screen, MCP placement rows, the sign-in step, "Make SelfMCP your AI's memory" and the
last screen. Synthetic homes only."""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path
from typing import Any

import pytest

from selfmcp_installer.clients import instructions
from selfmcp_installer.clients.rewrite import LATER, SIGNED_IN, login, login_form
from selfmcp_installer.contracts.state import ClientRewrite, UploadSummary
from selfmcp_installer.contracts.ui import Answers, validate_answers
from selfmcp_installer.migrate.describe import describe
from selfmcp_installer.scan import HostReader, ScanPhase, scan, tree
from selfmcp_installer.scan.options import OWNER_SKIP, ScanOptions, load_options, save_options
from selfmcp_installer.scan.phase import CHECK_FORM, CHOICES_FORM, TREE_FIELD, choices_form
from selfmcp_installer.summary import write_summary
from selfmcp_installer.testing import FakeWizard, materialize, new_state
from selfmcp_installer.trash.gates import GateResult
from selfmcp_installer.trash.groups import GroupItem, GroupPlan
from selfmcp_installer.trash.phase import CleanupPhase, group_form
from selfmcp_installer.wizard import render

pytestmark = pytest.mark.m5


@pytest.fixture
def home(tmp_path: Path) -> Any:
    fx = materialize("macos", tmp_path / "fx", images=False)
    rd = HostReader(os="macos", placeholder=fx.is_placeholder)
    return fx, rd, scan("macos", fx.env, reader=rd)


# ------------------------------------------------------------------ file tree

def test_tree_counts_sizes_and_minimal_skips(home: Any) -> None:
    _fx, rd, res = home
    nodes = tree.build_tree(res, rd.size)
    files = tree.files_of(res)
    assert sum(n.files for n in nodes) == len(files)
    assert {n.label for n in nodes} >= {"Claude Code (~/.claude)"}
    choices = tree.choices(nodes)
    assert len({c.value for c in choices}) == len(choices)
    every = {c.value for c in choices}
    assert tree.skips(nodes, every) == ()
    sub = next(k for n in nodes for k in tree.children(n) if k.folder and k.files > 1)
    # unticking a folder and a file inside it gives the folder only
    inner = tree.walk([sub])
    picked = every - {sub.value} - {n.value for n in inner}
    assert tree.skips(nodes, picked) == (sub.rel,)
    mv, _mb, lv, _lb = tree.counts(nodes, (sub.rel,))
    assert lv == sub.files and mv + lv == len(files)


def test_scanner_leaves_skipped_paths_unread(home: Any) -> None:
    fx, rd, res = home
    nodes = tree.build_tree(res, rd.size)
    vault = next(n for n in nodes if n.rel.startswith("vaults/"))
    md = "home/.claude/CLAUDE.md"
    again = scan("macos", fx.env, reader=rd, options=ScanOptions(skip=(vault.rel, md)))
    rels = {rel for rel, _p in tree.files_of(again)}
    assert not any(r.startswith(vault.rel + "/") for r in rels) and md not in rels
    skipped = {f.source_path.name for f in again.of("excluded")
               if f.payload.get("reason") == OWNER_SKIP}
    assert "CLAUDE.md" in skipped and len(skipped) > 1


def test_skip_list_survives_save_and_load(tmp_path: Path) -> None:
    save_options(tmp_path, ScanOptions(skip=("vaults/A/Private", "home/.claude/CLAUDE.md")))
    got = load_options(tmp_path)
    assert got is not None and got.skip == ("home/.claude/CLAUDE.md", "vaults/A/Private")
    assert got.skipped("vaults/a/private/x.md") and not got.skipped("vaults/A/Privateer.md")


def test_scan_screen_has_folded_details_and_the_tree(home: Any) -> None:
    _fx, rd, res = home
    form = choices_form(res, tree.build_tree(res, rd.size))
    groups = {f.group for f in form.fields if f.group}
    assert len(groups) == 1 and next(iter(groups)).startswith("Show details: all")
    t = form.field(TREE_FIELD)
    assert t.view == "tree" and set(t.default or ()) == {c.value for c in t.choices}
    assert form.field("mcps").items and form.field("sizes").view == "bars"
    html = render.render_form(form, csrf="x")
    assert '<details class="more">' in html and html.count('type="checkbox"') == len(t.choices)
    assert "<script" not in html


def test_unticked_folder_is_checked_then_saved(tmp_path: Path) -> None:
    fx = materialize("macos", tmp_path / "fx", images=False)
    phase = ScanPhase(fx.env, tmp_path / "selfmcp", reader=lambda o: HostReader(
        os=o, placeholder=fx.is_placeholder))
    dropped: dict[str, str] = {}

    def answer(form: Any) -> Answers:
        t = form.field(TREE_FIELD)
        folder = next(c for c in t.choices if c.parent is not None
                      and any(k.parent == c.value for k in t.choices))
        dropped["label"] = folder.label
        return Answers(form.id, {TREE_FIELD: tuple(c.value for c in t.choices
                                                   if c.value != folder.value)})

    ui = FakeWizard(answers={CHOICES_FORM: answer, CHECK_FORM: {"next": "ok"}})
    asyncio.run(phase.run(new_state("macos"), ui))
    assert [f.id for f in ui.asked] == [CHOICES_FORM, CHECK_FORM]
    assert "stay" in (ui.asked[1].intro or "") and dropped["label"] in (ui.asked[1].intro or "")
    opts = load_options(tmp_path / "selfmcp")
    assert opts is not None and len(opts.skip) == 1
    assert opts.skip[0].endswith("/" + dropped["label"])
    assert phase.last is not None
    assert not any(r.startswith(opts.skip[0] + "/") for r, _ in tree.files_of(phase.last))


# ------------------------------------------------------------------ placement

def test_describe_uses_catalog_then_known_names_then_kind() -> None:
    assert describe("telegram", {}) == "Reads and sends your Telegram messages"
    cat = {"catalog_id": "fetch", "draft": {"description": "Fetch one page. More text."}}
    assert describe("x", cat) == "Fetch one page"
    assert describe("zz", {"draft": {"description": "npm package zz-mcp."}}) == \
        "Runs the npm package zz-mcp"
    assert describe("zz", None).startswith("An MCP server")


# ------------------------------------------------------------------ sign-in

def _ctx(**kw: Any) -> Any:
    return types.SimpleNamespace(server_url="https://mcp.example.com/mcp",
                                 device_name="work-laptop", mode="cloud",
                                 board={"claude_code": "ok", "codex": "now"}, **kw)


def test_login_screen_needs_an_explicit_answer_and_shows_every_app() -> None:
    form = login_form("codex", _ctx(), started=True)
    f = form.field("signin")
    assert f.required and f.default is None
    assert {c.value for c in f.choices} == {SIGNED_IN, LATER}
    assert "codex mcp login self" in (f.help or "")
    assert "browser tab opens" in (form.intro or "")
    states = {i.label: i.state for i in form.field("apps").items}
    assert states == {"Claude Code": "ok", "Codex": "now"}
    with pytest.raises(ValueError):
        validate_answers(form, Answers(form.id, {}))


def test_skipping_an_app_says_how_to_do_it_later() -> None:
    runner = types.SimpleNamespace(which=lambda _p: None)
    ui = FakeWizard(answers={"clients.opencode.login": {"signin": LATER}})
    ok = asyncio.run(login("opencode", _ctx(runner=runner), ui))
    assert ok is False and any("opencode mcp auth self" in fix for _, _, fix in ui.problems)
    ui2 = FakeWizard(answers={"clients.cursor.login": {"signin": SIGNED_IN}})
    assert asyncio.run(login("cursor", _ctx(runner=runner), ui2)) is True


def test_cli_login_runs_beside_the_screen() -> None:
    """``codex mcp login`` waits for the browser: it must not block the screen."""
    import threading

    started, release = threading.Event(), threading.Event()

    def run(argv: Any, *, timeout: float = 120.0) -> Any:
        started.set()
        release.wait(5)

    runner = types.SimpleNamespace(which=lambda p: f"/usr/bin/{p}", run=run)
    ui = FakeWizard(answers={"clients.codex.login": {"signin": SIGNED_IN}})
    assert asyncio.run(login("codex", _ctx(runner=runner), ui)) is True
    assert started.wait(2) and "We started the sign-in" in (ui.asked[0].intro or "")
    release.set()


# ------------------------------------------------------------------ instructions

def _md_group(path: Path, intact: bool = True) -> GroupPlan:
    return GroupPlan("claude-md", "Claude Code CLAUDE.md", "files",
                     (GroupItem(path, path.stat().st_size, "0" * 64, intact),))


def test_memory_is_the_default_with_a_preview(tmp_path: Path) -> None:
    md = tmp_path / "CLAUDE.md"
    md.write_text("# me\nold rules\n")
    form = group_form(_md_group(md), GateResult(True, False, True, ("no backup",)), "Trash")
    assert form.title == "Your AI's instructions (CLAUDE.md)"
    choice = form.field("choice")
    assert choice.default == "memory" and choice.choices[0].label.endswith("(recommended)")
    assert next(c for c in choice.choices if c.value == "trash").disabled
    preview = form.field("preview")
    assert preview.default == instructions.block("claude_code")
    assert "search_tools" in str(preview.default) and "notes_write" in str(preview.default)
    html = render.render_form(form, csrf="x")
    assert "selfmcp:begin" in html and '<pre class="preview">' in html
    unsure = group_form(_md_group(md, intact=False), GateResult(False, False, True, ()),
                        "Trash")
    assert unsure.field("choice").default == "keep"


def test_adopt_backs_up_rewrites_and_rollback_restores(tmp_path: Path) -> None:
    md = tmp_path / "home" / "CLAUDE.md"
    md.parent.mkdir()
    md.write_text("# me\nold rules\n")
    sd = tmp_path / "selfmcp"
    done = instructions.adopt(md, "claude_code", sd)
    text = md.read_text()
    assert text.startswith(instructions.BEGIN) and instructions.END in text
    assert text.endswith("\n\n# me\nold rules\n")  # the owner's rules stay, under it
    assert done.backup.read_text() == "# me\nold rules\n"
    # a second install updates the block in place, keeping lines around it
    md.write_text("mine above\n" + text + "mine below\n")
    instructions.adopt(md, "claude_code", sd)
    assert md.read_text().count(instructions.BEGIN) == 1
    assert md.read_text().startswith("mine above") and "mine below" in md.read_text()
    lines = instructions.restore_all(sd)
    assert md.read_text() == "mine above\n" + text + "mine below\n"
    assert lines and "restored" in lines[0]
    assert json.loads((sd / instructions.RECORD).read_text()) == []


def test_rollback_leaves_an_edited_file_alone(tmp_path: Path) -> None:
    md = tmp_path / "CLAUDE.md"
    md.write_text("old\n")
    sd = tmp_path / "selfmcp"
    instructions.adopt(md, "claude_code", sd)
    md.write_text("the owner edited this\n")
    lines = instructions.restore_all(sd)
    assert md.read_text() == "the owner edited this\n" and "left as it is" in lines[0]


def test_cleanup_memory_choice_rewrites_and_records(tmp_path: Path) -> None:
    md = tmp_path / "CLAUDE.md"
    md.write_text("old\n")
    sd = tmp_path / "selfmcp"
    mover = types.SimpleNamespace(os_name="macos", selfmcp_dir=sd)
    phase = CleanupPhase(groups=lambda _s: [_md_group(md)], mover=mover)  # type: ignore[arg-type]
    ui = FakeWizard(answers={"cleanup.claude-md": {"choice": "memory"}})
    st = asyncio.run(phase.run(new_state("macos"), ui))
    assert st.cleanup[0].choice == "memory" and instructions.BEGIN in md.read_text()
    # resumed: not asked again
    ui2 = FakeWizard(answers={})
    asyncio.run(phase.run(st, ui2))
    assert ui2.asked == []


# ------------------------------------------------------------------ last screen

def test_last_screen_has_link_numbers_prompts_attention_and_undo(tmp_path: Path) -> None:
    (tmp_path / "migration.json").write_text(json.dumps({"connected": {
        "a": {"name": "telegram", "status": "connected"},
        "b": {"name": "krea", "status": "setup", "link": "https://mcp.example.com/p/k"}}}))
    st = new_state("macos")
    st = st.touch(
        target=st.target.model_copy(update={"canonical_url": "https://mcp.example.com/mcp"}),
        upload=UploadSummary(files=12, vault_items=3),
        clients=(ClientRewrite(client="claude_code", config_path="/x", self_added=True,
                               login_done=True, verified=True),
                 ClientRewrite(client="codex", config_path="/y")))
    lines = write_summary(st, tmp_path)
    fin = getattr(lines, "finale", None)
    assert fin is not None and fin.server_url == "https://mcp.example.com/mcp"
    assert dict((label, n) for n, label in fin.numbers)["of 2 AI apps connected"] == 1
    labels = [i.label for i in fin.attention]
    assert "krea needs a sign-in or a value" in labels
    assert "Codex is not connected yet" in labels
    html = render.page("Ready", render.render_done(lines, fin), nonce="n")
    assert "Your SelfMCP is live" in html and "Open your panel" in html
    assert "What do you know about me? Use self." in html and "rollback-clients" in html
    assert "codex mcp login self" in html and "<script" not in html
    assert "Full report" in html  # the plain summary is still there, folded
    plain = render.render_done(list(lines))
    assert "SelfMCP is ready" in plain  # without a finale: the old screen

"""Gated cleanup to the OS Trash (ARCH §13.7): groups, gates, Recycle Bin checks, moves."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest
from wsmigrate_fakes import FolderTrash

from selfmcp_installer.contracts import AnswersInvalid, CleanupGroup, ClientRewrite
from selfmcp_installer.paths.host import long_path
from selfmcp_installer.testing import FakeWizard, materialize, new_state
from selfmcp_installer.trash.gates import KEEP_LABEL, evaluate
from selfmcp_installer.trash.groups import (
    UploadedFile,
    build_groups,
    group_of,
    load_upload_manifest,
    sha256_file,
)
from selfmcp_installer.trash.mover import LOG_NAME, Mover
from selfmcp_installer.trash.phase import CleanupPhase, group_form
from selfmcp_installer.trash.recycle import (
    DRIVE_FIXED,
    UNKNOWN_CAPACITY_MAX,
    BinCheck,
    MacTrashProbe,
    WindowsRecycleBinProbe,
    default_probe,
    drive_root,
)

pytestmark = pytest.mark.m5


def _posix_as_c(path):
    """The Windows fixture runs on a POSIX host in CI: its absolute paths act as C:."""
    return drive_root(path) or ("C:\\" if path.startswith("/") else None)


@pytest.fixture(params=["macos", "windows"])
def fx(request, tmp_path):
    return materialize(request.param, tmp_path / "fx", images=False)


def _vaults(fx):
    return {v["name"]: fx.path(v["path"]) for v in fx.expected["vaults"]}


def _uploaded(fx, *, redact: str = "Accounts.md"):
    """Upload records for every file under the home, as the upload phase would write."""
    out = []
    for p in sorted(fx.home.rglob("*")):
        if not p.is_file() or fx.is_placeholder(p):  # placeholders are never uploaded
            continue
        local = sha256_file(p)
        sent = hashlib.sha256(b"redacted").hexdigest() if p.name == redact else local
        out.append(UploadedFile(p, fx.rel(p), local, sent, sent))
    return out


class FakeBinApi:
    def __init__(self, kind=DRIVE_FIXED, has=True, nuke=False, cap=None):
        self.kind, self.has, self.nuke, self.cap = kind, has, nuke, cap

    def drive_type(self, root):
        return self.kind

    def has_recycle_bin(self, root):
        return self.has

    def nuke_on_delete(self, root):
        return self.nuke

    def max_capacity_bytes(self, root):
        return self.cap


def _gated_state(fx, *, backup="s3", restic=True, manifest=True, verified=True):
    st = new_state(fx.os)
    st = st.touch(owner=st.owner.model_copy(update={"backup": backup}))
    st = st.with_phase("verify", status="done",
                       detail={"manifest_ok": manifest, "restic_verified": restic})
    rec = ClientRewrite(client="claude_code", config_path="x", self_added=True,
                        login_done=True, verified=verified)
    return st.touch(clients=(rec,))


def _mover(fx, tmp_path, probe=None):
    return Mover(fx.os, fx.env, fx.home / ".selfmcp", probe or MacTrashProbe(),
                 FolderTrash(tmp_path / "TRASH"), vaults=_vaults(fx))


# ------------------------------------------------------------------ groups

def test_groups_offer_only_content_never_excluded_or_configs(fx):
    groups = {g.group: g for g in build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))}
    assert set(groups) == {"obsidian-notes", "obsidian-journal", "claude-md", "claude-skills",
                           "claude-agents", "claude-commands", "claude-memory",
                           "codex-agents-md", "codex-skills"}
    paths = {i.path for g in groups.values() for i in g.items}
    for row in fx.expected["excluded"]:
        assert fx.path(row["file"]) not in paths
    for ro in fx.expected["read_only"]:
        assert fx.path(ro) not in paths
    assert not any(p.name in (".claude.json", "config.toml", "settings.json", "mcp.json",
                              "claude_desktop_config.json", "obsidian.json") for p in paths)
    assert not any(".obsidian" in p.parts for p in paths)
    assert groups["obsidian-notes"].intact
    assert len(groups["obsidian-notes"].items) == fx.expected["vaults"][0]["notes"]


def test_sync_roots_are_flagged(fx):
    groups = {g.group: g for g in build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))}
    if fx.os == "macos":
        assert groups["obsidian-journal"].sync == {"icloud"}
        assert groups["obsidian-notes"].sync == frozenset()
    else:  # OneDrive Known Folder Move holds the Notes vault
        assert groups["obsidian-notes"].sync == {"onedrive"}
        assert groups["obsidian-journal"].sync == {"icloud"}


def test_changed_or_unconfirmed_files_are_not_intact(fx):
    up = _uploaded(fx)
    vaults = _vaults(fx)
    notes = next(u for u in up if u.local_path.name == "Welcome.md")
    notes.local_path.write_text("edited after upload")
    garden = next(u for u in up if u.local_path.name == "Garden.md")
    up[up.index(garden)] = UploadedFile(garden.local_path, garden.server_path,
                                        garden.local_sha256, garden.sent_sha256, None)
    g = next(g for g in build_groups(up, fx.os, fx.env, vaults) if g.group == "obsidian-notes")
    bad = {i.path.name: i.reason for i in g.items if not i.intact}
    assert bad == {"Welcome.md": "changed since the upload",
                   "Garden.md": "the server copy does not match what was uploaded"}
    assert not g.intact


def test_upload_manifest_round_trip(tmp_path, fx):
    up = _uploaded(fx)[:3]
    p = tmp_path / "upload-manifest.jsonl"
    p.write_text("".join(json.dumps({"local_path": str(u.local_path),
                                     "server_path": u.server_path,
                                     "local_sha256": u.local_sha256,
                                     "sent_sha256": u.sent_sha256,
                                     "server_sha256": u.server_sha256}) + "\n" for u in up))
    assert load_upload_manifest(p) == up
    assert load_upload_manifest(tmp_path / "missing") == []


def test_group_of_memory_needs_the_memory_folder(fx):
    claude = fx.home / ".claude" / "projects" / "p"
    assert group_of(claude / "memory" / "a.md", fx.os, fx.env, {})[0] == "claude-memory"
    assert group_of(claude / "notes.md", fx.os, fx.env, {}) is None
    assert group_of(fx.home / "random.txt", fx.os, fx.env, {}) is None


# ------------------------------------------------------------------ gates

@pytest.mark.parametrize("kw,ok", [
    ({}, True),
    ({"backup": "none"}, False),
    ({"backup": None}, False),
    ({"restic": False}, False),
    ({"manifest": False}, False),
    ({"verified": False}, False),
])
def test_gates(fx, kw, ok):
    g = next(g for g in build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))
             if g.group == "claude-md")
    res = evaluate(g, _gated_state(fx, **kw))
    assert res.enabled is ok
    assert bool(res.reasons) is not ok


def test_no_clients_rewritten_means_no_cleanup(fx):
    g = build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))[0]
    st = _gated_state(fx).touch(clients=())
    assert not evaluate(g, st).enabled


def test_duplicate_config_groups_skip_the_backup_gate(fx):
    from dataclasses import replace

    g = replace(build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))[0],
                kind="config_entries")
    assert evaluate(g, _gated_state(fx, backup="none", restic=False)).enabled


def test_state_refuses_trash_while_gated():
    with pytest.raises(ValueError, match="gates"):
        CleanupGroup(group="claude-md", items=1, enabled=False, choice="trash")


def test_disabled_form_refuses_trash_answer(fx):
    g = build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))[0]
    gate = evaluate(g, _gated_state(fx, backup="none"))
    form = group_form(g, gate, "Trash")
    (field,) = form.fields
    assert field.default == "keep"
    assert [c.label for c in field.choices if not c.disabled] == [KEEP_LABEL]
    assert "no verified off-site backup" in form.intro


# ------------------------------------------------------------------ Recycle Bin rules

@pytest.mark.parametrize("api,reason", [
    (FakeBinApi(kind=4), "network drive"),
    (FakeBinApi(kind=5), "CD/DVD"),
    (FakeBinApi(has=False), "no Recycle Bin"),
    (FakeBinApi(nuke=True), "delete files right away"),
    (FakeBinApi(cap=10), "too large"),
])
def test_windows_probe_refuses_what_would_be_deleted_for_good(api, reason):
    chk = WindowsRecycleBinProbe(api).check("D:\\Notes\\a.md", 100)
    assert not chk.ok and reason in chk.reason


def test_windows_probe_allows_a_fitting_file():
    assert WindowsRecycleBinProbe(FakeBinApi(cap=1000)).check("C:\\a.md", 100).ok
    assert WindowsRecycleBinProbe(FakeBinApi(kind=2)).check("E:\\a.md", 1).ok


def test_paths():
    assert drive_root("D:\\Users\\sam\\a.md") == "D:\\"
    assert drive_root("\\\\?\\C:\\x") == "C:\\"
    assert drive_root("\\\\server\\share\\a") == "\\\\server\\share\\"
    long_unc = long_path("\\\\fs\\home\\u\\" + "d" * 300 + "\\x.md", "windows")
    assert long_unc.startswith("\\\\?\\UNC\\")
    assert drive_root(long_unc) == "\\\\fs\\home\\"  # the share, never C:
    assert drive_root("\\\\?\\unc\\fs\\home\\x") == "\\\\fs\\home\\"
    for bad in ("notes\\a.md", "a.md", "C:a.md", "\\a.md", ""):
        assert drive_root(bad) is None, bad


def test_long_unc_path_on_a_share_is_kept():
    class ByRoot(FakeBinApi):
        def drive_type(self, root):
            return 4 if root.startswith("\\\\") else DRIVE_FIXED

    path = long_path("\\\\fs\\home\\u\\" + "d" * 300 + "\\x.md", "windows")
    chk = WindowsRecycleBinProbe(ByRoot()).check(path, 10)
    assert not chk.ok and "network" in chk.reason
    chk = WindowsRecycleBinProbe(FakeBinApi()).check("relative\\x.md", 10)
    assert not chk.ok and "known drive" in chk.reason


def test_unknown_bin_capacity_keeps_large_files():
    probe = WindowsRecycleBinProbe(FakeBinApi(cap=None))
    assert probe.check("C:\\a.md", 1024).ok
    chk = probe.check("C:\\big.bin", UNKNOWN_CAPACITY_MAX + 1)
    assert not chk.ok and "could not be read" in chk.reason


def test_an_unreadable_file_is_kept_and_the_rest_still_move(fx, tmp_path, monkeypatch):
    from selfmcp_installer.trash import mover as M

    g = next(g for g in build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))
             if g.group == "claude-skills")
    assert len(g.items) >= 2
    locked = g.items[0].path
    real = M.sha256_file

    def sha(p):
        if Path(p).name == locked.name and Path(p).parent.name == locked.parent.name:
            raise PermissionError("locked")
        return real(p)

    monkeypatch.setattr(M, "sha256_file", sha)
    probe = (WindowsRecycleBinProbe(FakeBinApi(), _posix_as_c) if fx.os == "windows"
             else MacTrashProbe())
    rep = _mover(fx, tmp_path, probe).move(g.group, g.items)
    reasons = dict(rep.skipped)
    assert "PermissionError" in reasons[locked] and locked.exists()
    assert len(rep.moved) == len(g.items) - 1


def test_default_probe():
    assert isinstance(default_probe("macos"), MacTrashProbe)
    if sys.platform != "win32":
        with pytest.raises(RuntimeError):
            default_probe("windows")


# ------------------------------------------------------------------ mover

def test_move_logs_and_warns(fx, tmp_path):
    g = next(g for g in build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))
             if g.group == "obsidian-journal")
    probe = (WindowsRecycleBinProbe(FakeBinApi(), _posix_as_c) if fx.os == "windows"
             else MacTrashProbe())
    m = _mover(fx, tmp_path, probe)
    rep = m.move(g.group, g.items)
    assert len(rep.moved) == len(g.items) and not rep.skipped
    assert all(not p.exists() for p in rep.moved)
    assert len(list((tmp_path / "TRASH").iterdir())) == len(g.items)
    assert rep.warnings and "iCloud" in rep.warnings[0]
    rows = [json.loads(x) for x in (fx.home / ".selfmcp" / LOG_NAME).read_text().splitlines()]
    assert [r["result"] for r in rows] == ["trashed"] * len(g.items)
    assert all(r["sync"] == "icloud" and len(r["sha256"]) == 64 for r in rows)
    assert not any(fx.values[k] in json.dumps(rows) for k in fx.values)


def test_mover_rechecks_every_file_right_before_the_move(fx, tmp_path):
    groups = {g.group: g for g in build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))}
    g = groups["obsidian-notes"]
    changed, gone = g.items[0].path, g.items[1].path
    changed.write_text("edited during the wizard")
    gone.rename(gone.with_suffix(".moved-by-user"))
    m = _mover(fx, tmp_path)
    rep = m.move(g.group, g.items)
    reasons = dict(rep.skipped)
    assert reasons[changed] == "changed since the upload"
    assert reasons[gone] == "no longer a regular file"
    assert changed.exists()
    assert len(rep.moved) == len(g.items) - 2


def test_mover_refuses_excluded_and_config_paths_even_if_asked(fx, tmp_path):
    from selfmcp_installer.trash.groups import GroupItem

    bad = [fx.path(fx.expected["excluded"][0]["file"]), fx.path(fx.expected["read_only"][0]),
           fx.home / ".claude.json", fx.home / ".selfmcp" / "install.log"]
    items = [GroupItem(p, p.stat().st_size, sha256_file(p), True) for p in bad]
    trash = FolderTrash(tmp_path / "TRASH")
    m = Mover(fx.os, fx.env, fx.home / ".selfmcp", MacTrashProbe(), trash)
    rep = m.move("forced", items)
    assert rep.moved == [] and len(rep.skipped) == len(bad)
    assert trash.sent == []
    assert all(p.exists() for p in bad)


def test_mover_on_windows_skips_what_the_bin_cannot_hold(fx, tmp_path):
    g = build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))[0]
    m = Mover("windows", fx.env, fx.home / ".selfmcp",
              WindowsRecycleBinProbe(FakeBinApi(nuke=True), _posix_as_c),
              FolderTrash(tmp_path / "T"))
    if fx.os != "windows":
        pytest.skip("runs with the windows fixture")
    rep = m.move(g.group, g.items)
    assert rep.moved == [] and all("right away" in r for _, r in rep.skipped)
    assert all(i.path.exists() for i in g.items)


def test_os_refusal_and_silent_failure_count_as_kept(fx, tmp_path):
    g = next(g for g in build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))
             if g.group == "claude-skills")
    trash = FolderTrash(tmp_path / "T", refuse={str(g.items[0].path)})

    class NoOp:
        def send(self, path):
            return None

    rep = Mover(fx.os, fx.env, fx.home / ".selfmcp", MacTrashProbe(), trash).move(
        g.group, g.items[:1])
    assert rep.skipped[0][1].startswith("the OS refused")
    rep = Mover(fx.os, fx.env, fx.home / ".selfmcp", MacTrashProbe(), NoOp()).move(
        g.group, g.items[:1])
    assert rep.skipped[0][1] == "the OS did not move it"


# ------------------------------------------------------------------ phase

async def test_phase_default_keep_and_gated_trash(fx, tmp_path):
    groups = build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))
    phase = CleanupPhase(lambda s: groups, _mover(fx, tmp_path))
    ui = FakeWizard(answers={f"cleanup.{g.group}": {"choice": "keep"} for g in groups})
    st = await phase.run(_gated_state(fx), ui)
    assert all(c.choice == "keep" and c.enabled and c.moved == 0 for c in st.cleanup)
    assert all(i.path.exists() for g in groups for i in g.items)

    gated = _gated_state(fx, restic=False)
    ui = FakeWizard(answers={f"cleanup.{groups[0].group}": {"choice": "trash"}})
    with pytest.raises(AnswersInvalid):
        await CleanupPhase(lambda s: groups, _mover(fx, tmp_path)).run(gated, ui)
    assert all(i.path.exists() for i in groups[0].items)


async def test_phase_moves_a_chosen_group_and_resumes(fx, tmp_path):
    groups = build_groups(_uploaded(fx), fx.os, fx.env, _vaults(fx))
    target = next(g for g in groups if g.group == "claude-agents")
    answers = {f"cleanup.{g.group}": {"choice": "keep"} for g in groups}
    answers[f"cleanup.{target.group}"] = {"choice": "trash"}
    phase = CleanupPhase(lambda s: groups, _mover(fx, tmp_path))
    st = await phase.run(_gated_state(fx), FakeWizard(answers=dict(answers)))
    rec = next(c for c in st.cleanup if c.group == target.group)
    assert rec.choice == "trash" and rec.moved == len(target.items)
    ui = FakeWizard(answers=dict(answers))
    st2 = await phase.run(st, ui)
    assert next(c for c in st2.cleanup if c.group == target.group) == rec
    assert f"cleanup.{target.group}" not in [f.id for f in ui.asked]
    assert not phase.check(st2)


def test_bincheck_default_reason():
    assert BinCheck(False).reason is None


# ------------------------------------------------------------------ the real OS Trash

@pytest.mark.skipif(not (sys.platform == "win32" or os.environ.get("SELFMCP_REAL_TRASH")),
                    reason="moves a file into this computer's Trash: Windows CI, or "
                           "SELFMCP_REAL_TRASH=1 on a dev machine")
def test_real_trash_on_a_fixture_copy(tmp_path):
    from selfmcp_installer.trash.groups import GroupItem
    from selfmcp_installer.trash.mover import Send2TrashBackend

    os_name = "windows" if sys.platform == "win32" else "macos"
    home = tmp_path / "home"
    f = home / ".claude" / "CLAUDE.md"
    f.parent.mkdir(parents=True)
    f.write_text("fixture copy for the real Trash test\n")
    env = ({"USERPROFILE": str(home)} if os_name == "windows" else {"HOME": str(home)})
    probe = default_probe(os_name)
    item = GroupItem(f, f.stat().st_size, sha256_file(f), True)
    m = Mover(os_name, env, home / ".selfmcp", probe, Send2TrashBackend())
    rep = m.move("claude-md", [item])
    assert rep.moved == [f] and not f.exists()
    assert Path(m.log_path).is_file()

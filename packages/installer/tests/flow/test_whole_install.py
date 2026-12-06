"""The whole install through the daemon on a synthetic home (PLAN M5 acceptance, ADR 0067).

Every phase from the provider modules runs for real (scan, filter, upload + migration +
device, verify, clients, cleanup, connectors) together with the wizard's owner and
recovery-kit phases. Provisioning (phases 1, 3, 4) is replaced by scripted phases here;
``make e2e-install-provision`` proves it on a fresh fake VPS. The server side is the
in-memory ``FakeInstallerHub`` (the real routes are WS-SetupAPI, open in PLAN M5).

``FIXTURE=macos|windows`` (``make e2e-install``) narrows the run to one home.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from wizard_fakes import FakeOwnerApi, mac_host, owner_script, windows_host
from wsmigrate_fakes import FolderTrash, RecordingRunner, repo_catalog

from selfmcp_installer.clients import configs as C
from selfmcp_installer.contracts import PHASE_ORDER, Answers, Form
from selfmcp_installer.contracts.state import dump_state
from selfmcp_installer.daemon import Daemon, FlowContext, SelfmcpHome, collect_phases
from selfmcp_installer.testing import FakeWizard, ScriptedPhase, materialize, new_state
from selfmcp_installer.testing.hub import FakeInstallerHub
from selfmcp_installer.trash.recycle import MacTrashProbe
from selfmcp_installer.upload.runtime import Runtime

pytestmark = [pytest.mark.m5, pytest.mark.fixtures]

OSES = [o for o in ("macos", "windows") if os.environ.get("FIXTURE", o) == o]
URL = "https://hub.example.test/mcp"
CLIENTS = ("claude_code", "claude_desktop", "cursor", "codex", "opencode")


class Sink:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def offer(self, filename: str, data: bytes, media_type: str) -> str:
        self.data[filename] = data
        return "/download/kit"


class World:
    def __init__(self, os_name: str, tmp_path: Path, *, backup_verified: bool) -> None:
        self.fx = materialize(os_name, tmp_path / "fx")  # type: ignore[arg-type]
        self.os = os_name
        self.hub = FakeInstallerHub()
        if backup_verified:
            self.hub.verified_backup("s3")
        self.owner_api = FakeOwnerApi()
        self.trash = FolderTrash(tmp_path / "Trash")
        self.runner = RecordingRunner()
        make = windows_host if os_name == "windows" else mac_host
        host = make(self.fx.home)
        home = SelfmcpHome.of(host)
        home.ensure()
        self.sink = Sink()
        self.ctx = FlowContext(host=host, home=home, installer_version="0.1.0.dev0",
                               downloads=self.sink, api=self.hub,
                               owner_session=self._login)
        self.ctx.extra.update({
            "env": self.fx.env, "owner_api": self.owner_api, "runner": self.runner,
            "probe": _NoneRunning(), "catalog": repo_catalog(),
            "trash_backend": self.trash, "trash_probe": MacTrashProbe(),
            "ocr_loader": lambda _n: None, "uv_path": None,
            "clients_options": {"poll_attempts": 2, "sleep": _noop}})
        self.mcp_json = {p: p.read_bytes() for p in self.fx.home.rglob(".mcp.json")}
        log = home.log_path
        self.log_before = log.read_text() if log.is_file() else ""  # fixture's own lines

    async def _login(self) -> Any:
        return self.hub.login()

    # ------------------------------------------------------------ wizard script

    def _verify(self, form: Form) -> Answers:
        client = form.id.split(".")[1]
        if client == "claude_desktop":
            self.hub.call(client, uuid4(), kind="account_surface")
        else:
            dev = next(iter(self.hub.devices))
            self.hub.call(client, dev)
        return Answers(form.id, {"done": True})

    def wizard(self) -> FakeWizard:
        answers: dict[str, Any] = owner_script(api=self.owner_api)
        answers |= {"recovery_kit.save": {"saved": True},
                    "scan.choices": {"memory": "move"},  # default keep: tests/scan
            "upload.device": {"name": "test-computer"},
                    "upload.placement": {},  # keep every suggestion (ADR 0085)
                    "connectors.review": {"done": True},
                    "clients.helper": {"helper": "no"}}
        for c in CLIENTS:
            answers[f"clients.{c}.login"] = {"signin": "signed_in"}
            answers[f"clients.{c}.verify"] = self._verify
            answers[f"clients.{c}.retry"] = {"next": "skip"}
        wiz = _Defaults(answers=answers)
        return wiz

    async def run(self) -> Any:
        mine = collect_phases(self.ctx, "cloud")
        scripted = [ScriptedPhase(p) for p in ("preflight", "ssh", "provision")]
        provided = [p for p in mine if p.id not in ("preflight", "ssh", "provision")]
        st = new_state(self.os)  # type: ignore[arg-type]
        st = st.touch(target=st.target.model_copy(update={"canonical_url": URL}))
        self.ctx.home.save(st)
        self.wiz = self.wizard()
        return await asyncio.wait_for(
            Daemon(self.ctx, self.wiz, [*scripted, *provided], poll=0.01,
                   idle_limit=0.1).run(st), 60)


class _Defaults(FakeWizard):
    """Unscripted forms: the cleanup screens pick "trash" (the gates must still hold);
    the filter review keeps its defaults (confirmed hits ticked)."""

    async def ask(self, form: Form) -> Answers:
        if form.id not in self.answers:
            if form.id.startswith("cleanup."):
                choice = "trash" if any(c.value == "trash" for f in form.fields
                                        for c in f.choices) else "keep"
                self.asked.append(form)
                return Answers(form.id, {"choice": choice})
            if form.id == "filter.review":
                self.asked.append(form)
                return Answers(form.id, {})
        return await super().ask(form)


class _NoneRunning:
    def running(self, client: str) -> bool:
        return False


async def _noop(_s: float) -> None:
    return None


def _uploaded_text(hub: FakeInstallerHub) -> str:
    return "\n".join(v.decode("utf-8", "replace") for v in hub.files.values())


@pytest.mark.parametrize("os_name", OSES)
@pytest.mark.parametrize("backup_verified", [False, True], ids=["no-backup", "backup"])
async def test_whole_install_on_the_synthetic_home(tmp_path: Path, os_name: str,
                                                   backup_verified: bool) -> None:
    w = World(os_name, tmp_path, backup_verified=backup_verified)
    out = await w.run()
    assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()
                      if r.status != "done"}
    exp = w.fx.expected
    hub = w.hub

    # migration equals expected.yaml: drafts, offered first-party connectors, device facts
    plan = Runtime.of(w.ctx).plan(out.os)
    assert sorted(d.name for d in plan.drafts) == sorted(exp["drafts"])
    assert list(plan.offered) == exp["offered"]
    assert len(hub.drafts) == len(exp["drafts"])
    assert len(hub.devices) == 1
    dev_id, dev = next(iter(hub.devices.items()))
    assert dev["name"] == "test-computer" and dev["source"] == "installer"
    for k, v in exp["device_facts"].items():
        got = dev["facts"].get(k)
        assert (sorted(got) if isinstance(got, list) else got) == \
            (sorted(v) if isinstance(v, list) else v), k
    assert out.upload is not None and out.upload.device_id == dev_id
    # ADR 0085: tools kept here are described (no values) for a later move from the panel
    local = hub.local_entries.get(dev_id, {})
    assert set(local) <= set(exp["device_facts"]["local_mcps"])
    if "browser" in local:
        assert local["browser"]["args"][-2:] == ["--browser", "chrome"]
    if "blender" in local:
        assert local["blender"] == {"fixed": True}
    assert out.upload.vault_items == len(hub.vault) + len(hub.documents)
    assert out.upload.files == len(hub.files)

    # every issued token, and every computer connection that verified a client, is
    # bound to this device (cloud: the consent picker; local: the issued static tokens)
    assert all(t.device_id == dev_id for t in hub.tokens)
    computer = [c for c in hub.conns if c.device_kind == "computer"]
    assert computer and all(c.device_id == dev_id for c in computer)

    # filter: detected values went to the vault, never up in a file; excluded never read
    text = _uploaded_text(hub)
    vault_values = "\n".join(hub.vault.values())
    for p in exp["planted"]:
        value = w.fx.values[p["id"]]
        if p["expect"] == "detect":
            assert value not in text, p["id"]
            assert value in vault_values, p["id"]
        elif p["expect"] == "excluded":
            assert value not in text and value not in vault_values, p["id"]
    for ex in exp["excluded"]:
        assert not any(k.endswith(Path(ex["file"]).name) for k in hub.files), ex
    assert not any(k.endswith(".jsonl") for k in hub.files)

    # project .mcp.json untouched; local-only entries kept; migrated ones removed
    for p, data in w.mcp_json.items():
        assert p.read_bytes() == data
    names = {(e.client, e.name) for e in C.all_entries(out.os, w.fx.env)}
    for row in exp["migration"]:
        if row["scope"] == "project":
            continue
        key = (row["client"], row["name"])
        if row.get("kept"):
            assert key in names, key
    for c in out.clients:
        assert c.verified and c.self_added, c.client

    # cleanup: never before hash + backup + client checks; then only confirmed files
    verify = out.phases["verify"].detail
    assert verify["manifest_ok"] is True
    assert verify["restic_verified"] is backup_verified
    if backup_verified:
        assert w.trash.sent, "every gate holds: the owner's 'trash' choice moves files"
        moved = {Path(p).name for p in w.trash.sent}
        assert not any(n.endswith((".jsonl", ".json", ".toml")) for n in moved)
    else:
        assert w.trash.sent == []
        assert all(not g.enabled and not g.moved for g in out.cleanup)

    # recovery kit was offered; no secret in the saved state or the log
    assert any(d.startswith(b"%PDF") for d in w.sink.data.values())
    # the last screen is saved too (ADR 0103): what moved, what stayed, how to undo
    summary = (w.ctx.home.root / "summary.md").read_text()
    for name in exp["drafts"]:
        assert name in summary
    assert "rollback-clients" in summary and "backups" in summary
    raw = dump_state(out).decode() + w.ctx.home.log_path.read_text()[len(w.log_before):]
    raw += summary
    for p in exp["planted"]:
        assert w.fx.values[p["id"]] not in raw, p["id"]
    assert set(PHASE_ORDER) == set(out.phases)


async def test_upload_refuses_a_file_changed_after_review(tmp_path: Path) -> None:
    """A reviewed note edited before the upload: the review runs again, and the new
    secret is moved too."""
    from selfmcp_installer.contracts.phase import step

    w = World("macos", tmp_path, backup_verified=False)
    phases = {p.id: p for p in collect_phases(w.ctx, "cloud")}
    st = new_state("macos")
    st = st.touch(target=st.target.model_copy(update={"canonical_url": URL}))
    wiz = w.wizard()
    st = await step(phases["scan"], st, wiz)
    st = await step(phases["filter"], st, wiz)
    note = w.fx.path("home/Documents/Notes/Dev/Keys.md")
    added = "".join(["sk", "-ant-", "api03-", "Q" * 6, "x7" * 20])
    note.write_text(note.read_text() + f"\nnew key: {added}\n")
    st = await step(phases["upload"], st, wiz)
    assert st.phases["upload"].status == "done", st.phases["upload"].message
    assert added not in _uploaded_text(w.hub)
    assert added in "\n".join(w.hub.vault.values())


async def test_without_the_server_api_phase_8_stops_plainly(tmp_path: Path) -> None:
    from selfmcp_installer.contracts.phase import step

    w = World("macos", tmp_path, backup_verified=False)
    w.ctx.api = None
    phases = {p.id: p for p in collect_phases(w.ctx, "cloud")}
    st = new_state("macos")
    st = await step(phases["upload"], st, w.wizard())
    assert st.phases["upload"].status == "failed"
    assert "installer API" in (st.phases["upload"].message or "")



@pytest.mark.skipif(os.name == "nt", reason="symlinks need admin rights on Windows")
@pytest.mark.parametrize("os_name", OSES)
async def test_whole_install_with_a_symlinked_skill_folder(tmp_path: Path,
                                                           os_name: str) -> None:
    """A skill folder linked to a dotfiles checkout (ADR 0069): its files go up flagged
    upload-only, nothing outside the home is uploaded otherwise, and with every cleanup
    gate open and "trash" picked on every screen nothing outside the home is moved."""

    outside = tmp_path / "dotfiles"
    skill = outside / "linked-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Linked skill\nlives in a dotfiles checkout\n")
    (outside / "unrelated.md").write_text("never part of the install\n")
    before = {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()}

    w = World(os_name, tmp_path, backup_verified=True)
    link = w.fx.home / ".claude" / "skills" / "linked-skill"
    link.symlink_to(skill, target_is_directory=True)
    out = await w.run()
    assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()
                      if r.status != "done"}

    _check_link_escape(w, link, outside, before)


def _check_link_escape(w: World, link: Path, outside: Path,
                       before: dict[Path, bytes]) -> None:
    import json

    # uploaded: the linked skill (upload-only) and nothing else from outside the home
    home_real = w.fx.home.resolve()
    rows = [json.loads(x) for x in (w.ctx.home.root / "upload-manifest.jsonl")
            .read_text().splitlines() if x.strip()]
    linked = [r for r in rows if r["server_path"].startswith(
        "home/.claude/skills/linked-skill/")]
    assert linked and all(r.get("upload_only") for r in linked)
    for r in rows:
        real = Path(r["local_path"]).resolve()
        if not real.is_relative_to(home_real):
            assert r.get("upload_only"), r["server_path"]
    assert not any("unrelated" in k for k in w.hub.files)

    # trashed: only files inside the home; the dotfiles checkout is byte-identical
    assert w.trash.sent, "the gates hold: other content is moved"
    for sent in w.trash.sent:
        assert not Path(sent).is_relative_to(link), sent
        assert Path(sent).parent.resolve().is_relative_to(home_real), sent
    assert {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()} == before


async def test_an_mcp_the_server_cannot_run_stays_in_its_app(tmp_path: Path) -> None:
    """A server without the connector runtime takes remote MCPs only (ADR 0103): the
    rest stay in the AI apps and the install still finishes."""
    w = World("macos", tmp_path, backup_verified=False)
    real = w.hub.connect_entry

    async def remote_only(owner: Any, *, entry: str, files: Any = (),
                          origin: str = "") -> Any:
        body = next(iter(json.loads(entry)["mcpServers"].values()))
        if "url" not in body:
            return {"status": "unsupported", "message": "packages are turned off"}
        return await real(owner, entry=entry, files=files, origin=origin)

    w.hub.connect_entry = remote_only  # type: ignore[method-assign]
    out = await w.run()
    assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()}
    cc = json.loads((w.fx.home / ".claude.json").read_text())["mcpServers"]
    assert "web-search" in cc and "sequential-thinking" in cc
    assert "docs-remote" not in cc
    summary = (w.ctx.home.root / "summary.md").read_text()
    assert "Not moved (the server could not take it): web-search" in summary
    form = next(f for f in w.wiz.asked if f.id == "connectors.review")
    assert "Running on your server now:" in (form.intro or "")
    assert "docs-remote" in (form.intro or "")

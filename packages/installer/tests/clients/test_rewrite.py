"""Client rewrite on the synthetic homes: add self -> login -> verify -> remove (§13.8)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import tomllib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from wsmigrate_fakes import FakeClaudeCli, FakeHub, FakeProbe, RecordingRunner, repo_catalog

from selfmcp_core.connectors.secretscan import is_secret
from selfmcp_installer.clients import configs as C
from selfmcp_installer.clients.phase import ClientsPhase
from selfmcp_installer.clients.rewrite import ClientsContext, complete, rewrite_all
from selfmcp_installer.clients.rollback import rollback_clients
from selfmcp_installer.contracts import Answers, step
from selfmcp_installer.contracts.types import CLIENT_IDS
from selfmcp_installer.migrate.ledger import Ledger
from selfmcp_installer.migrate.plan import plan_migration
from selfmcp_installer.migrate.upload import MigrationContext, push_plan
from selfmcp_installer.testing import FakeWizard, materialize, new_state
from selfmcp_installer.trash.gates import evaluate

pytestmark = pytest.mark.m5
URL = "https://hub.example.net/mcp"
HELPER_SRC = str(Path(__file__).resolve().parents[3] / "device-helper" / "src")


async def _noop(_s):
    return None


class World:
    """A materialized home + fake server + fake clients, wired like phase 10."""

    def __init__(self, os_name, tmp_path, *, cli=True, mode="cloud"):
        self.fx = materialize(os_name, tmp_path / "fx", images=False)
        self.env = self.fx.env
        self.original = {e.key: dict(e.body) for e in C.all_entries(os_name, self.env)}
        self.plan = plan_migration(C.entry_findings(os_name, self.env), repo_catalog())
        self.hub = FakeHub()
        self.owner = self.hub.login()
        self.state = new_state(os_name, mode=mode)
        self.selfmcp = self.fx.home / ".selfmcp"
        self.events: list[str] = []
        self.runner = RecordingRunner()
        if cli:
            self.runner.programs["claude"] = "/usr/local/bin/claude"
            self.runner.hooks.append(FakeClaudeCli(self.fx.home / ".claude.json",
                                                   log=self.events))
        self.probe = FakeProbe()
        self.ledger = Ledger(self.selfmcp / "migration.json", str(self.state.install_id))
        self.verify_mode = "ok"  # ok | none | other-device
        self.mode = mode

    async def prepare(self):
        mctx = MigrationContext(self.hub, self.owner, self.ledger, self.runner)
        await push_plan(self.plan, mctx, self.state, FakeWizard())
        dev = await self.hub.register_device(self.owner, name="work-laptop",
                                             os=self.state.os, facts={})
        self.device_id = dev.id
        return self

    def ctx(self, mode="cloud"):
        url = URL if mode == "cloud" else "http://127.0.0.1:8765/mcp"
        return ClientsContext(self.hub, self.owner, self.device_id, "work-laptop", url,
                              self.state.os, self.env, self.plan, self.ledger, self.selfmcp,
                              self.runner, self.probe, mode=mode, poll_attempts=2,
                              sleep=_noop)

    def _verify(self, form):
        client = form.id.split(".")[1]
        self.events.append(f"verify {client}")
        for path, names in self.plan.removals(client).items():  # nothing removed yet
            present = {e.name for e in C.read_entries(self._cf(client, path))}
            assert set(names) <= present, (client, names)
        if self.verify_mode == "ok":
            if client == "claude_desktop":
                self.hub.call(client, uuid4(), kind="account_surface")
            else:
                self.hub.call(client, self.device_id, via_token=self.mode == "local")
        elif self.verify_mode == "other-device":
            self.hub.call(client, uuid4())
        return Answers(form.id, {"done": True})

    def _cf(self, client, path):
        return next(cf for cf in C.config_files(self.state.os, self.env)
                    if cf.client == client and cf.path == path)

    def wizard(self, **extra):
        answers = {}
        for c in CLIENT_IDS:
            answers[f"clients.{c}.login"] = {"signin": "signed_in"}
            answers[f"clients.{c}.verify"] = self._verify
            answers[f"clients.{c}.retry"] = {"next": "skip"}
            answers[f"clients.{c}.close"] = self._close
            answers[f"clients.{c}.replace_self"] = {}
        answers.update(extra)
        return FakeWizard(answers=answers)

    def _close(self, form):
        self.probe.running_clients.discard(form.id.split(".")[1])
        return Answers(form.id, {"done": True})

    def names(self, client):
        out = {}
        for cf in C.config_files(self.state.os, self.env):
            if cf.client == client:
                out[cf.path] = {e.name for e in C.read_entries(cf) if e.project is None}
        return out


@pytest.fixture(params=["macos", "windows"])
async def world(request, tmp_path):
    return await World(request.param, tmp_path).prepare()


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


async def test_full_rewrite_only_self_and_local_entries_remain(world):
    project_mcp = world.fx.path(world.fx.expected["read_only"][0])
    before = _sha(project_mcp)
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    assert complete(state, world.plan)
    recs = {c.client: c for c in state.clients}
    assert set(recs) == {"claude_code", "claude_desktop", "cursor", "codex", "opencode"}
    oc = json.loads((world.fx.home / ".config" / "opencode" / "opencode.json").read_text())
    assert set(oc["mcp"]) == {"self"} and oc["mcp"]["self"]["type"] == "remote"
    assert oc["model"] == "example/model-large"  # the rest of the file is untouched
    for client, rec in recs.items():
        assert rec.self_added and rec.login_done and rec.verified
        want = {n for ns in world.plan.removals(client).values() for n in ns}
        assert set(rec.removed) == want
        kept = {m["name"] for m in world.fx.expected["migration"]
                if m["client"] == client and m.get("kept") and m["scope"] != "project"}
        for path, names in world.names(client).items():
            assert not names & want, (client, path)
            expect = kept if client == "claude_desktop" else kept | {"self"}
            assert names <= expect | {"self"}
        assert set(rec.kept) >= kept
    cc = json.loads((world.fx.home / ".claude.json").read_text())
    local = {m["name"] for m in world.fx.expected["migration"]
             if m["client"] == "claude_code" and m["scope"] == "user" and m.get("kept")}
    assert "local-files" in local
    assert set(cc["mcpServers"]) == {"self"} | local
    assert cc["mcpServers"]["self"] == {"url": URL}
    assert cc["numStartups"] == 12
    (proj,) = cc["projects"].values()
    assert "garden-db" in proj["mcpServers"]  # project entries stay
    assert _sha(project_mcp) == before  # project .mcp.json untouched (O22)
    codex = tomllib.loads((world.fx.home / ".codex" / "config.toml").read_text())
    assert codex["model"] == "example-model"
    assert codex["mcp_servers"] == {"self": {"url": URL, "tool_timeout_sec": 300}}
    cur = json.loads((world.fx.home / ".cursor" / "mcp.json").read_text())
    assert cur["mcpServers"] == {"self": {"url": URL}}


async def test_order_add_login_verify_then_remove(world):
    await rewrite_all(world.state, world.wizard(), world.ctx())
    ev = world.events
    assert ev.index("mcp add self") < ev.index("verify claude_code")
    removes = [i for i, e in enumerate(ev) if e.startswith("mcp remove")]
    assert removes and min(removes) > ev.index("verify claude_code")
    adds = [c for c in world.runner.calls if c[1:3] == ("mcp", "add")]
    assert adds[0][3:] == ("--transport", "http", "--scope", "user", "self", URL)


@pytest.mark.parametrize("mode", ["none", "other-device"])
async def test_unverified_client_keeps_every_entry(world, mode):
    world.verify_mode = mode
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    assert not complete(state, world.plan)
    for rec in state.clients:
        assert rec.self_added and rec.login_done and not rec.verified and rec.removed == ()
    for client in ("cursor", "codex"):
        for path, names in world.plan.removals(client).items():
            assert set(names) <= world.names(client)[path]
    assert not any(c[1:3] == ("mcp", "remove") for c in world.runner.calls)


async def test_resume_after_skip_finishes_without_repeating(world):
    world.verify_mode = "none"
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    adds = len([c for c in world.runner.calls if c[1:3] == ("mcp", "add")])
    world.verify_mode = "ok"
    ui = world.wizard()
    state = await rewrite_all(state, ui, world.ctx())
    assert complete(state, world.plan)
    assert len([c for c in world.runner.calls if c[1:3] == ("mcp", "add")]) == adds
    assert not any(f.id.endswith(".login") for f in ui.asked)


async def test_without_claude_cli_the_client_must_be_closed(tmp_path):
    w = await World("macos", tmp_path, cli=False).prepare()
    w.probe.running_clients.add("claude_code")
    ui = w.wizard()
    state = await rewrite_all(w.state, ui, w.ctx())
    assert any(f.id == "clients.claude_code.close" for f in ui.asked)
    rec = next(c for c in state.clients if c.client == "claude_code")
    assert rec.verified and "docs-remote" in rec.removed
    cc = json.loads((w.fx.home / ".claude.json").read_text())
    assert set(cc["mcpServers"]) == {"self", "local-files", "browser", "blender"}


async def test_client_that_stays_open_is_a_problem_and_the_others_go_on(tmp_path):
    w = await World("macos", tmp_path, cli=False).prepare()
    w.probe.running_clients.add("claude_code")
    ui = w.wizard(**{"clients.claude_code.close": {"done": True}})  # says closed, is not
    phase = ClientsPhase(lambda s: w.ctx(), home=w.fx.home)
    res = await step(phase, w.state, ui)
    assert res.phases["clients"].status == "done"
    (_item, reason, fix), = [p for p in ui.problems if p[0] == "Claude Code"]
    assert "still running" in reason and "old MCP entries stay" in fix
    assert {c.client for c in res.clients} >= {"cursor", "codex"}  # the others went on
    assert not any(c.client == "claude_code" for c in res.clients)


async def test_backups_are_redacted_and_owner_only(world):
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    folder = world.fx.home / ".selfmcp" / "backups"
    files = sorted(f for f in folder.rglob("*.json") if not f.name.endswith(".full.json"))
    cfs = C.config_files(world.state.os, world.env)
    assert len(files) == len(cfs)
    text = "".join(f.read_text() for f in files)
    for v in world.fx.values.values():
        assert v not in text
    assert "«moved to vault:" in text
    # ADR 0103: next to each redacted backup, the full copy and the file as it was
    origs = {f.read_bytes() for f in folder.rglob("*.orig")}
    assert len(origs) == len(files) and len(list(folder.rglob("*.full.json"))) == len(files)
    if world.state.os == "macos" and os.name != "nt":
        (ts,) = folder.iterdir()
        assert stat.S_IMODE(ts.stat().st_mode) == 0o700
        assert {stat.S_IMODE(f.stat().st_mode) for f in ts.iterdir()} == {0o600}
    assert all(c.backup_dir and c.config_path for c in state.clients)


async def test_rollback_restores_the_exact_entries(world):
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    state = state.with_phase("clients", status="done")
    new, rep = await rollback_clients(state, hub=world.hub, owner=world.owner,
                                      runner=world.runner, probe=world.probe)
    assert rep.problems == ["claude.ai: remove the custom connector self in Settings > "
                            "Connectors"]
    after = {e.key: dict(e.body) for e in C.all_entries(world.state.os, world.env)}
    assert {k for k in after if k.endswith("/self")} == set()
    assert after == world.original
    assert all(not c.verified and not c.removed for c in new.clients)


async def test_rollback_without_the_vault_value_refuses_that_entry(world):
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    world.hub.vault.clear()
    for f in (world.fx.home / ".selfmcp" / "backups").rglob("*.full.json"):
        f.unlink()  # an install before ADR 0103 had no full copy
    _, rep = await rollback_clients(state, hub=world.hub, owner=world.owner,
                                    runner=world.runner, probe=world.probe)
    assert any("docs-remote" in p and "again" in p for p in rep.problems)
    cc = json.loads((world.fx.home / ".claude.json").read_text())
    assert "docs-remote" not in cc["mcpServers"]
    assert "«" not in json.dumps(cc)  # a placeholder is never written back


async def test_local_mode_uses_device_bound_static_tokens(tmp_path):
    w = await World("macos", tmp_path, mode="local").prepare()
    ui = w.wizard()
    state = await rewrite_all(w.state, ui, w.ctx(mode="local"))
    assert not any(f.id.endswith(".login") for f in ui.asked)
    toks = [t for t in w.hub.tokens if t.purpose == "local_client"]
    assert len(toks) == 4 and all(t.device_id == w.device_id for t in toks)
    recs = {c.client: c for c in state.clients}
    assert "claude_desktop" not in recs  # claude.ai cannot reach 127.0.0.1: not rewritten
    desktop = {n for ns in w.names("claude_desktop").values() for n in ns}
    want = {n for ns in w.plan.removals("claude_desktop").values() for n in ns}
    assert want and want <= desktop  # every Desktop entry stays
    assert complete(state, w.plan)  # ... and it does not block the phase
    assert evaluate(SimpleNamespace(intact=True, items=(), kind="config_entries"),
                    state).clients_ok  # nor the cleanup gate
    cur = json.loads((w.fx.home / ".cursor" / "mcp.json").read_text())
    tok = next(t for t in toks if t.token.get_secret_value()
               in cur["mcpServers"]["self"]["headers"]["Authorization"])
    assert tok.device_id == w.device_id
    codex = tomllib.loads((w.fx.home / ".codex" / "config.toml").read_text())
    assert codex["mcp_servers"]["self"]["http_headers"]["Authorization"].startswith("Bearer ")
    for t in toks:  # tokens never reach the state
        assert t.token.get_secret_value() not in state.model_dump_json()


async def test_codex_comments_and_layout_survive(tmp_path):
    w = await World("macos", tmp_path).prepare()
    p = w.fx.home / ".codex" / "config.toml"
    p.write_text("# my settings\n" + p.read_text() + "\n[profiles.fast]\nmodel = \"m\"\n")
    await rewrite_all(w.state, w.wizard(), w.ctx())
    text = p.read_text()
    assert text.startswith("# my settings\n")
    assert "[profiles.fast]" in text and "team-notes" not in text


async def test_phase_offers_and_installs_the_helper(tmp_path, monkeypatch):
    w = await World("macos", tmp_path).prepare()
    monkeypatch.syspath_prepend(HELPER_SRC)
    phase = ClientsPhase(lambda s: w.ctx(), home=w.fx.home, uv_path=Path("/opt/uv/bin/uv"))
    ui = w.wizard(**{"clients.helper": {"helper": "yes"}})
    res = await step(phase, w.state, ui)
    assert res.phases["clients"].status == "done", res.phases["clients"].message
    cc = next(c for c in res.clients if c.client == "claude_code")
    assert cc.helper_hook
    (helper,) = [t for t in w.hub.tokens if t.purpose == "helper"]
    assert helper.device_id == w.device_id and helper.scopes == frozenset({"device:facts"})
    assert w.ledger.helper_connection == str(helper.connection_id)
    assert phase.check(res)


async def test_phase_without_helper_choice(tmp_path):
    w = await World("macos", tmp_path).prepare()
    phase = ClientsPhase(lambda s: w.ctx(), home=w.fx.home, uv_path=None)
    res = await step(phase, w.state, w.wizard())
    assert res.phases["clients"].status == "done"
    assert not any(t.purpose == "helper" for t in w.hub.tokens)


# ------------------------------------------------------------------ review fixes (ADR 0066)

def _same_name_superseded(w):
    """A second ``telegram`` entry, in Cursor, with another API_HASH."""
    p = w.fx.home / ".cursor" / "mcp.json"
    data = json.loads(p.read_text())
    other = secrets.token_hex(16)
    while not is_secret("API_HASH", other):  # value detection is entropy-based
        other = secrets.token_hex(16)
    data["mcpServers"]["telegram"] = {"command": "uvx", "args": ["mcp-telegram"],
                                      "env": {"API_ID": "123456", "API_HASH": other}}
    p.write_text(json.dumps(data, indent=2))
    w.original = {e.key: dict(e.body) for e in C.all_entries(w.state.os, w.env)}
    w.plan = plan_migration(C.entry_findings(w.state.os, w.env), repo_catalog())
    return other


async def test_same_name_superseded_entries_keep_their_own_values(tmp_path):
    w = World("macos", tmp_path)
    other = _same_name_superseded(w)
    await w.prepare()
    sup = [it for it in w.plan.items if it.name == "telegram"]
    assert {it.action for it in sup} == {"superseded"} and len(sup) == 2
    titles = [s.title for it in sup for s in it.secrets]
    assert len(set(titles)) == len(titles)
    assert all("telegram" not in t for t in titles)  # generic titles
    assert other in w.hub.vault.values()
    assert w.fx.values["telegram_api_hash"] in w.hub.vault.values()
    state = await rewrite_all(w.state, w.wizard(), w.ctx())
    assert complete(state, w.plan)
    _, rep = await rollback_clients(state, hub=w.hub, owner=w.owner, runner=w.runner,
                                    probe=w.probe)
    assert all("again" not in p for p in rep.problems)
    after = {e.key: dict(e.body) for e in C.all_entries(w.state.os, w.env)}
    assert after == w.original
    cur = json.loads((w.fx.home / ".cursor" / "mcp.json").read_text())
    assert cur["mcpServers"]["telegram"]["env"]["API_HASH"] == other


async def test_rollback_with_the_vault_down_uses_the_full_copy(world):
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    world.hub.fail.add("read_secret")  # MCP values bound on the server cannot be read
    state, rep = await rollback_clients(state, hub=world.hub, owner=world.owner,
                                        runner=world.runner, probe=world.probe)
    assert all("again" not in p and "by hand" not in p for p in rep.problems)
    after = {e.key: dict(e.body) for e in C.all_entries(world.state.os, world.env)}
    assert after == world.original


async def test_rollback_with_the_vault_down_can_be_run_again(world):
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    for f in (world.fx.home / ".selfmcp" / "backups").rglob("*.full.json"):
        f.unlink()
    world.hub.fail.add("read_secret")
    state, rep = await rollback_clients(state, hub=world.hub, owner=world.owner,
                                        runner=world.runner, probe=world.probe)
    assert any("run rollback-clients again" in p for p in rep.problems)
    cur = json.loads((world.fx.home / ".cursor" / "mcp.json").read_text())
    assert "self" in cur["mcpServers"]  # not removed while entries are missing
    rec = next(c for c in state.clients if c.client == "cursor")
    assert rec.removed and rec.self_added and rec.verified
    world.hub.fail.clear()
    state, rep = await rollback_clients(state, hub=world.hub, owner=world.owner,
                                        runner=world.runner, probe=world.probe)
    assert all("again" not in p and "by hand" not in p for p in rep.problems)
    after = {e.key: dict(e.body) for e in C.all_entries(world.state.os, world.env)}
    assert after == world.original
    assert all(not c.removed for c in state.clients)


async def test_a_value_changed_after_the_upload_blocks_removal(tmp_path):
    w = await World("macos", tmp_path).prepare()
    p = w.fx.home / ".cursor" / "mcp.json"
    data = json.loads(p.read_text())
    data["mcpServers"]["docs-remote"]["url"] = ("https://mcp.example.com/mcp?api_key="
                                                + secrets.token_hex(16))
    p.write_text(json.dumps(data))
    w.plan = plan_migration(C.entry_findings(w.state.os, w.env), repo_catalog())
    phase = ClientsPhase(lambda s: w.ctx(), home=w.fx.home)
    ui = w.wizard()
    res = await step(phase, w.state, ui)
    assert res.phases["clients"].status == "done"  # recorded, the install goes on
    assert any("rerun the upload phase" in r for i, r, _ in ui.problems if i == "Cursor")
    assert "docs-remote" in json.loads(p.read_text())["mcpServers"]
    # the upload run stores the new value as a new vault item, then removal goes ahead
    before = len(w.hub.vault)
    await push_plan(w.plan, MigrationContext(w.hub, w.owner, w.ledger, w.runner), w.state,
                    FakeWizard())
    assert len(w.hub.vault) == before + 1


async def test_a_foreign_self_entry_is_never_overwritten(tmp_path):
    w = await World("macos", tmp_path).prepare()
    p = w.fx.home / ".cursor" / "mcp.json"
    data = json.loads(p.read_text())
    data["mcpServers"]["self"] = {"url": "https://elsewhere.example.org/mcp"}
    p.write_text(json.dumps(data))
    ui = w.wizard(**{"clients.cursor.replace_self": {"next": "stop"}})
    await rewrite_all(w.state, ui, w.ctx())
    assert any("own entry named self" in r for i, r, _ in ui.problems if i == "Cursor")
    assert json.loads(p.read_text())["mcpServers"]["self"]["url"].startswith(
        "https://elsewhere")


async def test_an_older_self_is_replaced_on_request_and_comes_back(tmp_path):
    """A reinstall: OpenCode still points self at the old server (ADR 0103)."""
    w = await World("macos", tmp_path).prepare()
    p = w.fx.home / ".config" / "opencode" / "opencode.json"
    data = json.loads(p.read_text())
    old = {"type": "remote", "url": "https://old.example.org/mcp", "enabled": True}
    data["mcp"]["self"] = old
    p.write_text(json.dumps(data))
    ui = w.wizard()  # the default answer: point self at the new server
    state = await rewrite_all(w.state, ui, w.ctx())
    assert any(f.id == "clients.opencode.replace_self" for f in ui.asked)
    assert json.loads(p.read_text())["mcp"]["self"]["url"] == URL
    state = state.with_phase("clients", status="done")
    await rollback_clients(state, hub=w.hub, owner=w.owner, runner=w.runner,
                           probe=w.probe)
    after = json.loads(p.read_text())["mcp"]
    assert after["self"] == old and "notes-remote" in after


async def test_verify_ignores_old_calls_and_old_other_connections(tmp_path):
    w = await World("macos", tmp_path).prepare()
    old = w.hub.call("cursor", w.device_id)  # another "other" client, before self
    w.hub.call("codex", w.device_id)  # a status call made before the screen
    calls = {"n": 0}

    def verify(form):
        client = form.id.split(".")[1]
        if client == "cursor":  # only the old "other" connection calls status again
            w.hub.call("cursor", w.device_id, conn=old)
        elif client == "claude_desktop":
            w.hub.call(client, uuid4(), kind="account_surface")
        elif client != "codex":
            w.hub.call(client, w.device_id)
        calls["n"] += 1
        return Answers(form.id, {"done": True})

    ui = w.wizard(**{f"clients.{c}.verify": verify for c in
                     ("claude_code", "claude_desktop", "cursor", "codex")})
    state = await rewrite_all(w.state, ui, w.ctx())
    recs = {c.client: c for c in state.clients}
    assert recs["claude_code"].verified
    assert not recs["cursor"].verified and not recs["codex"].verified
    assert "docs-remote" in json.loads((w.fx.home / ".cursor" / "mcp.json").read_text())[
        "mcpServers"]


async def test_records_hold_every_config_file_of_a_client(world):
    """Claude Desktop on Windows has a classic and an MSIX config: both are recorded,
    survive rollback, and stay off the server copy."""
    state = await rewrite_all(world.state, world.wizard(), world.ctx())
    want: dict[str, list[str]] = {}
    for cf in C.config_files(world.state.os, world.env):
        want.setdefault(cf.client, []).append(str(cf.path))
    for rec in state.clients:
        assert list(rec.config_paths) == want[rec.client], rec.client
        assert rec.config_path == rec.config_paths[0]
    if world.state.os == "windows":
        (desk,) = [c for c in state.clients if c.client == "claude_desktop"]
        assert len(desk.config_paths) == 2
    assert not any("config_path" in k for c in state.server_copy()["clients"] for k in c)
    new, _rep = await rollback_clients(state.with_phase("clients", status="done"),
                                       hub=world.hub, owner=world.owner,
                                       runner=world.runner, probe=world.probe)
    assert {c.client: c.config_paths for c in new.clients} == \
        {c.client: c.config_paths for c in state.clients}


# ------------------------------------------------- first real install (2026-12-06)

async def test_cli_sign_in_runs_off_the_loop_and_skip_means_sign_in_later(tmp_path):
    """`opencode mcp auth self` waits for the browser: it runs beside the screen (never in
    the event loop, which froze the wizard), the owner answers on the screen, and "skip"
    makes the client "sign in later" with the exact command; the install goes on."""
    import asyncio
    import threading
    import time

    from selfmcp_installer.clients.system import CommandResult

    w = await World("macos", tmp_path).prepare()
    w.runner.programs["opencode"] = "/usr/local/bin/opencode"
    seen: dict[str, object] = {}

    def slow_auth(argv):
        if argv[1:3] != ("mcp", "auth"):
            return None
        seen["thread"] = threading.current_thread() is not threading.main_thread()
        time.sleep(0.3)  # the browser sign-in that never comes
        return CommandResult(124, "", "timed out")

    w.runner.hooks.insert(0, slow_auth)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    t = asyncio.create_task(ticker())
    ui = w.wizard(**{"clients.opencode.login": {"signin": "later"}})
    state = await rewrite_all(w.state, ui, w.ctx())
    await asyncio.sleep(0.4)
    t.cancel()
    assert seen["thread"] is True and ticks >= 5  # the loop kept running meanwhile
    assert any(f.id == "clients.opencode.login" for f in ui.asked)  # explicit answer
    (item, _, fix), = [p for p in ui.problems if p[0].startswith("OpenCode")]
    assert "sign in later" in item and "opencode mcp auth self" in fix
    oc = next(c for c in state.clients if c.client == "opencode")
    assert oc.self_added and not oc.login_done and not oc.removed
    assert next(c for c in state.clients if c.client == "cursor").verified


async def test_every_old_self_in_claude_code_project_folders_is_removed(tmp_path):
    """A project-level self with the old address won over the new user-level one and
    Claude Code got "TLS handshake failed"."""
    w = await World("macos", tmp_path).prepare()
    p = w.fx.home / ".claude.json"
    data = json.loads(p.read_text())
    projects = data.setdefault("projects", {})
    projects["/work/old"] = {"mcpServers": {
        "self": {"type": "http", "url": "https://old.example.org/mcp"},
        "keep-me": {"command": "npx", "args": ["x"]}}}
    projects["/work/new"] = {"mcpServers": {"self": {"type": "http", "url": URL}}}
    p.write_text(json.dumps(data))
    ui = w.wizard()
    await rewrite_all(w.state, ui, w.ctx())
    after = json.loads(p.read_text())
    assert "self" not in after["projects"]["/work/old"]["mcpServers"]
    assert "keep-me" in after["projects"]["/work/old"]["mcpServers"]
    assert after["projects"]["/work/new"]["mcpServers"]["self"]["url"] == URL
    assert after["mcpServers"]["self"]["url"] == URL
    assert any("project folder" in line for line in ui.lines)
    # the backup taken first still holds the old entry byte for byte
    origs = list((w.selfmcp / "backups").rglob("claude_code-*.orig"))
    assert origs and any(b"old.example.org" in o.read_bytes() for o in origs)
    cfs = [cf for cf in C.config_files("macos", w.env) if cf.client == "claude_code"]
    assert all(not C.stale_project_selfs(cf, URL) for cf in cfs)


async def test_an_old_local_self_in_claude_desktop_is_removed(tmp_path):
    w = await World("macos", tmp_path).prepare()
    cf = next(cf for cf in C.config_files("macos", w.env) if cf.client == "claude_desktop")
    data = json.loads(cf.path.read_text())
    data.setdefault("mcpServers", {})["self"] = {
        "command": "npx", "args": ["mcp-remote", "https://old.example.org/mcp"]}
    cf.path.write_text(json.dumps(data))
    await rewrite_all(w.state, w.wizard(), w.ctx())
    assert "self" not in json.loads(cf.path.read_text()).get("mcpServers", {})

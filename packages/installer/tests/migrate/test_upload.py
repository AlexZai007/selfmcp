"""Phase 8 migration part: secrets -> vault, drafts with refs, device registration."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from wsmigrate_fakes import FakeHub, RecordingRunner, repo_catalog

from selfmcp_installer.clients.configs import entry_findings
from selfmcp_installer.contracts import Finding, step
from selfmcp_installer.migrate.ledger import Ledger
from selfmcp_installer.migrate.plan import plan_migration
from selfmcp_installer.migrate.upload import (
    MigrationContext,
    default_device_name,
    ledger_path,
    migrate_and_register,
)
from selfmcp_installer.testing import FakeWizard, materialize, new_state

pytestmark = pytest.mark.m5


def _findings(fx):
    out = list(entry_findings(fx.os, fx.env))
    reg = fx.path(next(v["path"] for v in fx.expected["vaults"]))
    out.append(Finding("obsidian_vault", reg, fx.os, {"name": "Notes"}))
    return out


@pytest.fixture(params=["macos", "windows"])
def setup(request, tmp_path):
    fx = materialize(request.param, tmp_path / "fx", images=False)
    findings = _findings(fx)
    plan = plan_migration(findings, repo_catalog())
    hub = FakeHub()
    hub.connect_entry = None  # the draft path of servers before ADR 0103 (tests/migrate/
    state = new_state(fx.os)  # test_connect.py covers the connect path)
    ctx = MigrationContext(hub, hub.login(),
                           Ledger(ledger_path(tmp_path / ".selfmcp"), str(state.install_id)),
                           RecordingRunner(), shell="zsh" if fx.os == "macos" else "git-bash")
    ui = FakeWizard(answers={"upload.device": {"name": "work-laptop"}})
    return fx, findings, plan, hub, state, ctx, ui


async def test_secrets_go_to_the_vault_and_drafts_hold_refs_only(setup):
    fx, findings, plan, hub, state, ctx, ui = setup
    new = await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    assert len(hub.drafts) == len(fx.expected["drafts"])
    assert set(hub.vault.values()) == {s.value.get_secret_value()
                                       for s in plan.vault_secrets()}
    for d in hub.drafts.values():
        assert set(d["secret_refs"].values()) <= set(hub.vault)
        assert d["origin"].startswith("config file ")
    by_id = {d.draft_id: d for d in plan.drafts}
    docs = next(d for d in hub.drafts.values()
                if d["manifest"]["id"] == by_id[plan.item("claude_code/docs-remote")
                                                .draft_id].draft_id)
    assert sorted(docs["secret_refs"]) == ["api_key", "authorization"]
    assert hub.vault[docs["secret_refs"]["api_key"]] == fx.values["remote_url_key"]
    assert new.upload.connector_drafts == len(hub.drafts)
    assert new.upload.vault_items == len(hub.vault)


async def test_device_registered_with_expected_facts(setup):
    fx, findings, plan, hub, state, ctx, ui = setup
    new = await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    (dev_id, dev), = hub.devices.items()
    assert new.upload.device_id == dev_id and new.upload.device_name == "work-laptop"
    exp = fx.expected["device_facts"]
    assert dev["os"] == exp["os"] == fx.os
    assert dev["facts"]["os"] == exp["os"]
    assert dev["facts"]["apps"] == exp["apps"]
    assert dev["facts"]["local_mcps"] == exp["local_mcps"]
    assert dev["facts"]["shell"] in ("zsh", "git-bash")
    assert hub.calls.index("register_device") > max(
        i for i, c in enumerate(hub.calls) if c == "create_draft")


async def test_resume_creates_nothing_twice(setup):
    fx, findings, plan, hub, state, ctx, ui = setup
    hub.fail.add("create_draft")
    res = await step(_Phase(plan, findings, ctx), state, ui)
    # one refused draft never stops the install: recorded, listed at the end
    assert res.phases["upload"].status == "done"
    assert ui.problems and all("no draft made" in r for _, r, _ in ui.problems)
    res = res.with_phase("upload", status="pending")  # resume --retry-problems
    n_vault = len(hub.vault)
    assert n_vault and not hub.drafts
    hub.fail.clear()
    ctx2 = MigrationContext(hub, ctx.owner, Ledger.load(ctx.ledger.path, ctx.ledger.install_id),
                            ctx.runner)
    ui2 = FakeWizard(answers={"upload.device": {"name": "work-laptop"}})
    res = await step(_Phase(plan, findings, ctx2), res, ui2)
    assert res.phases["upload"].status == "done"
    assert len(hub.vault) == n_vault
    res = await migrate_and_register(res, ui2, plan=plan, findings=findings, ctx=ctx2)
    assert len(hub.vault) == n_vault and len(hub.devices) == 1
    assert len(hub.drafts) == len(fx.expected["drafts"])


async def test_ledger_holds_no_secret_and_is_owner_only(setup, tmp_path):
    fx, findings, plan, hub, state, ctx, ui = setup
    await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    text = ctx.ledger.path.read_text("utf-8")
    for v in hub.vault.values():
        assert v not in text
    data = json.loads(text)
    assert data["device_id"] and data["drafts"] and data["vault_refs"]
    # Owner-only follows the target OS (the fixture), not the OS running the test.
    if fx.os == "windows":  # an owner-only ACL through icacls (fake runner)
        assert any(c[0] == "icacls" for c in ctx.runner.calls)
    else:  # POSIX mode bits; a Windows host cannot show them (st_mode is 0o666 there)
        assert not any(c[0] == "icacls" for c in ctx.runner.calls)
        if os.name != "nt":
            assert stat.S_IMODE(ctx.ledger.path.stat().st_mode) == 0o600


async def test_ledger_of_another_install_is_not_reused(tmp_path):
    p = tmp_path / "migration.json"
    led = Ledger(p, "a", {"t": "vault:1"})
    led.save("macos", RecordingRunner())
    assert Ledger.load(p, "a").vault_refs == {"t": "vault:1"}
    assert Ledger.load(p, "b").vault_refs == {}


async def test_windows_ledger_gets_an_owner_only_acl(tmp_path):
    runner = RecordingRunner()
    Ledger(tmp_path / "migration.json", "a").save("windows", runner)
    (call,) = runner.calls
    assert call[0] == "icacls" and "/inheritance:r" in call and call[-1].endswith(":F")


async def test_a_refused_vault_value_is_a_problem_not_a_stop(setup):
    _, findings, plan, hub, state, ctx, ui = setup
    hub.fail.add("put_secret")
    res = await step(_Phase(plan, findings, ctx), state, ui)
    assert res.phases["upload"].status == "done"
    assert ui.problems and all("not saved to the vault" in r for _, r, _ in ui.problems)
    # a draft never points at a value the vault does not hold
    assert all(not d["secret_refs"] for d in hub.drafts.values())


async def test_an_unreachable_server_pauses_the_phase(setup):
    from selfmcp_installer.device.hub import HubUnavailable

    _, findings, plan, hub, state, ctx, ui = setup

    async def down(*a, **k):
        raise HubUnavailable("your server did not answer (ConnectError)")

    hub.put_secret = down
    res = await step(_Phase(plan, findings, ctx), state, ui)
    assert res.phases["upload"].status == "failed"
    assert "vault" in res.phases["upload"].message


async def test_without_owner_session_nothing_is_written(setup):
    _, findings, plan, hub, state, ctx, ui = setup
    hub.sessions.clear()
    res = await step(_Phase(plan, findings, ctx), state, ui)
    assert res.phases["upload"].status == "failed"
    assert not hub.vault and not hub.drafts and not hub.devices


@pytest.mark.parametrize("node,name", [("Sams-MacBook.local", "Sams-MacBook"),
                                       ("", "my-computer"), ("ДЕСКТОП", "my-computer"),
                                       ("a" * 80, "a" * 40)])
def test_default_device_name(node, name):
    assert default_device_name(node) == name


class _Phase:
    id = "upload"

    def __init__(self, plan, findings, ctx):
        self.plan, self.findings, self.ctx = plan, findings, ctx

    def check(self, state):
        return False

    async def run(self, state, ui):
        return await migrate_and_register(state, ui, plan=self.plan, findings=self.findings,
                                          ctx=self.ctx)


def test_path_helpers(tmp_path):
    assert ledger_path(tmp_path) == tmp_path / "migration.json"
    assert isinstance(ledger_path(Path("x")), Path)

"""App side of backups (ADR 0078): the key set wrapped under VK and installed on a fresh
host, the runner's plan from the setup state, the CLI's refusals. Fakes only; the real
path is ``make test-backup`` / ``make e2e-restore``."""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyotp
import pytest
from fastapi.testclient import TestClient

from selfmcp_core.contracts.secrets import VaultLocked
from selfmcp_core.contracts.vault import VaultBadCredentials
from selfmcp_core.settings import Settings
from selfmcp_core.testing.m3_fakes import FakeVault
from selfmcp_server.ops.backup import keys as k
from selfmcp_server.ops.backup import service as svc

pytestmark = pytest.mark.m6
PASSWORD = "correct horse battery staple"


def key_dir(root: Path) -> Path:
    d = root / "secrets"
    d.mkdir(parents=True)
    for name in ("server.key", "outbox.key", "files.key"):
        (d / name).write_bytes(os.urandom(32))
    (d / "owner-bootstrap.token").write_text("t-" + secrets.token_hex(8))  # not a key
    (d / "notes.txt").write_text("not a key")
    return d


async def test_keys_are_wrapped_and_installed_on_a_fresh_host(tmp_path: Path) -> None:
    vault = FakeVault.unlocked()
    old = key_dir(tmp_path / "old")
    assert sorted(k.collect_app_keys(old)) == ["files.key", "outbox.key", "server.key"]
    res = await k.wrap_keys(vault, old)
    assert res["app_keys"] == ["files.key", "outbox.key", "server.key"]
    wrapped = old / k.WRAPPED
    assert stat.S_IMODE(wrapped.stat().st_mode) == 0o600

    # the fresh host: its own keys made at first start, the wrapped file restored
    new = tmp_path / "new" / "secrets"
    new.mkdir(parents=True)
    fresh = os.urandom(32)
    (new / "server.key").write_bytes(fresh)
    (new / "files.key").write_bytes((old / "files.key").read_bytes())  # same: untouched
    (new / k.WRAPPED).write_bytes(wrapped.read_bytes())
    vault.state.server_key = os.urandom(32)  # the new vaultd's own key
    out = await k.install_keys(vault, new)
    assert out == {"written": ["outbox.key", "server.key"], "unchanged": ["files.key"]}
    for name in ("server.key", "outbox.key", "files.key"):
        assert (new / name).read_bytes() == (old / name).read_bytes()
    replaced = list(new.glob("server.key.replaced-*"))
    assert len(replaced) == 1 and replaced[0].read_bytes() == fresh  # kept, not deleted


async def test_install_refuses_and_needs_the_vault(tmp_path: Path) -> None:
    d = key_dir(tmp_path)
    with pytest.raises(FileNotFoundError):
        await k.install_keys(FakeVault.unlocked(), d)
    vault = FakeVault.unlocked()
    await k.wrap_keys(vault, d)
    other = FakeVault.unlocked()
    other.state.recovery = "another vault"
    with pytest.raises(VaultBadCredentials):
        await k.install_keys(other, d)
    await vault.lock()
    with pytest.raises(VaultLocked):
        await k.wrap_keys(vault, d)


async def test_keeper_wraps_once_per_change_and_only_unlocked(tmp_path: Path) -> None:
    d = key_dir(tmp_path)
    vault = FakeVault.unlocked()
    keeper = k.KeyWrapKeeper(vault, d)
    await vault.lock()
    assert await keeper.tick() is False and not (d / k.WRAPPED).exists()
    await vault.unlock(password="correct horse")
    assert await keeper.tick() is True and (d / k.WRAPPED).exists()
    assert await keeper.tick() is False  # nothing changed
    (d / "calllog.key").write_bytes(os.urandom(32))
    assert await keeper.tick() is True
    vault.state.available = False
    (d / "more.key").write_bytes(os.urandom(32))
    assert await keeper.tick() is False  # never raises


@pytest.fixture
def h(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Any:
    from selfmcp_server.app import create_app
    from selfmcp_server.setup_api import get_service

    app = create_app(settings)
    with TestClient(app) as client:
        ctx = app.state.ctx
        s = get_service(ctx)
        s.deps.refresh()
        s.deps.vault = FakeVault()
        yield SimpleNamespace(c=client, svc=s, ctx=ctx)


def _setup(h: Any) -> dict[str, str]:
    hd = {"Authorization": f"Bearer {h.svc.tokens.issue()}"}
    assert h.c.post("/setup/api/owner", json={"password": PASSWORD}, headers=hd
                    ).status_code == 200
    secret = h.c.post("/setup/api/totp", headers=hd).json()["secret"]
    h.c.post("/setup/api/totp/confirm", json={"code": pyotp.TOTP(secret).now()}, headers=hd)
    return hd


def test_plan_from_the_setup_state(h: Any) -> None:
    with pytest.raises(svc.BackupNotConfigured):
        svc.target_plan(h.ctx)
    hd = _setup(h)
    key = "k" + secrets.token_hex(12)
    r = h.c.post("/setup/api/backup", headers=hd, json={
        "kind": "s3", "settings": {"bucket": "mine", "access_key_id": "AKID",
                                   "endpoint": "https://s3.example.org"},
        "secrets": {"secret_access_key": key}}).json()
    plan = svc.target_plan(h.ctx)
    assert plan["target"] == {"kind": "s3", "settings": {
        "bucket": "mine", "access_key_id": "AKID", "endpoint": "https://s3.example.org"}}
    assert plan["secrets"] == {"secret_access_key": key}
    assert plan["restic_password"] == r["restic_password"]
    # the setup state on disk holds neither in plain
    raw = (h.ctx.settings.data_dir / "setup" / "state.json").read_text()
    assert key not in raw and r["restic_password"] not in raw
    from selfmcp_updater.backup.plan import BackupPlan

    full = BackupPlan.from_json({**plan, "volumes": [], "app_version": "x",
                                 "migration_head": "y"})
    assert full.env()["AWS_ACCESS_KEY_ID"] == "AKID"


def test_no_backups_is_not_a_plan(h: Any) -> None:
    hd = _setup(h)
    h.c.post("/setup/api/backup", headers=hd, json={"kind": "none"})
    with pytest.raises(svc.BackupNotConfigured, match="switched off"):
        svc.target_plan(h.ctx)


async def test_mark_verified(h: Any) -> None:
    from datetime import UTC, datetime

    hd = _setup(h)
    h.c.post("/setup/api/backup", headers=hd, json={
        "kind": "s3", "settings": {"bucket": "b", "access_key_id": "a"},
        "secrets": {"secret_access_key": "s" + secrets.token_hex(8)}})
    when = datetime(2026, 12, 4, 2, 31, tzinfo=UTC)
    await svc._mark_verified(h.ctx, when)
    assert await h.svc.backup_status() == {"target": "s3", "verified_at": when.isoformat()}


def test_summary_and_volume_names(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [{"kind": "check", "state": "ok"}, {"kind": "backup", "state": "failed"},
            {"kind": "backup", "state": "ok"}]
    s = svc.summarize(runs)
    assert s["last_backup"]["state"] == "failed" and s["last_ok_backup"]["state"] == "ok"
    assert svc.volume_name("u_1", "state") == "selfmcp-conn-u_1-state"
    monkeypatch.setenv(svc.ORCH_PREFIX_ENV, "smx")
    assert svc.volume_name("u_1", "state") == "smx-conn-u_1-state"


def test_cli_refuses_two_unlock_secrets_and_bad_results(settings: Settings) -> None:
    from typer.testing import CliRunner

    from selfmcp_server.cli import build_cli

    runner = CliRunner()
    cli = build_cli(settings)
    r = runner.invoke(cli, ["backup", "restore-keys"],
                      input=json.dumps({"password": "a", "recovery_phrase": "b"}))
    assert r.exit_code != 0
    r = runner.invoke(cli, ["backup", "record"], input=json.dumps({"error": "boom"}))
    assert r.exit_code == 1
    r = runner.invoke(cli, ["backup", "plan"])
    assert r.exit_code == 3 and "no backup target" in r.output


# ------------------------------------------------- review fixes (ADR 0078 addendum)

async def test_a_key_made_while_locked_makes_the_backup_not_ok(tmp_path: Path) -> None:
    d = key_dir(tmp_path)
    vault = FakeVault.unlocked()
    assert k.key_set_state(d)["fresh"] is False  # nothing wrapped yet
    await k.wrap_keys(vault, d)
    assert k.key_set_state(d)["fresh"] is True
    assert (d / k.WRAPPED_FP).read_text().strip() == k.fingerprint(k.collect_app_keys(d))
    await k.wrap_keys(vault, d)  # the nightly re-wrap of the same set: nothing piles up
    assert not list(d.glob(f"{k.WRAPPED}.replaced-*"))
    await vault.lock()
    (d / "calllog.key").write_bytes(os.urandom(32))  # a module's first use, vault locked
    keeper = k.KeyWrapKeeper(vault, d)
    assert await keeper.tick() is False  # cannot wrap while locked
    assert k.key_set_state(d)["fresh"] is False
    ok = {"id": "bkp_1", "kind": "backup", "state": "ok", "snapshot_id": "ab12"}
    assert svc.judge(ok, keys_fresh=False) == ("failed", svc.KEYS_STALE)
    assert svc.judge(ok, keys_fresh=True) == ("ok", None)
    check = {"id": "bkp_2", "kind": "check", "state": "ok"}
    assert svc.judge(check, keys_fresh=False) == ("ok", None)  # a check holds no keys
    # the state the plan saw is what `record` judges by
    ctx = SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path, secrets_dir=d))
    assert svc._save_keys_state(ctx)["fresh"] is False  # type: ignore[arg-type]
    await vault.unlock(password="correct horse")
    assert await keeper.tick() is True
    assert svc._keys_fresh(ctx) is False  # type: ignore[arg-type]  # as of the plan
    assert svc._save_keys_state(ctx)["fresh"] is True  # type: ignore[arg-type]


async def test_keeper_cannot_overwrite_the_restored_keys(tmp_path: Path) -> None:
    """The race of a restore: the keeper ticks between unlock and unwrap."""
    vault = FakeVault.unlocked()
    old = key_dir(tmp_path / "old")
    await k.wrap_keys(vault, old)
    restored = (old / k.WRAPPED).read_bytes()
    new = tmp_path / "new" / "secrets"
    new.mkdir(parents=True)
    (new / "server.key").write_bytes(os.urandom(32))  # the fresh host's own key
    (new / k.WRAPPED).write_bytes(restored)
    keeper = k.KeyWrapKeeper(vault, new)
    (new / k.RESTORE_MARKER).write_text("restore-keys\n")
    assert await keeper.tick() is False  # honours the marker
    assert (new / k.WRAPPED).read_bytes() == restored
    # even without the marker (say it went stale), unwrap uses the bytes read before the
    # unlock, and the file is put back with the overwritten one kept aside
    (new / k.RESTORE_MARKER).unlink()
    assert await keeper.tick() is True and (new / k.WRAPPED).read_bytes() != restored
    out = await k.install_keys(vault, new, restored)
    assert "server.key" in out["written"]
    assert (new / k.WRAPPED).read_bytes() == restored
    assert (new / "server.key").read_bytes() == (old / "server.key").read_bytes()
    kept = list(new.glob(f"{k.WRAPPED}.replaced-*"))
    # both overwrites kept the file they replaced: nothing was lost on the way
    assert sorted(p.read_bytes() == restored for p in kept) == [False, True]
    assert not list(new.glob(f".{k.WRAPPED}.*"))  # no temporary file left behind
    assert k.key_set_state(new)["fresh"] is True


async def test_restore_closes_drafts_the_snapshot_left_open(tmp_path: Path) -> None:
    from selfmcp_core.clock import FrozenClock
    from selfmcp_core.contracts import Approval, ToolResult
    from selfmcp_core.testing.fakes import FakeCatalogStore, call_context, principal, tool_def
    from selfmcp_core.testing.m3_fakes import FakeInbox
    from selfmcp_server.modules.outbox.crypto import FILE_KEY_ID, FileSealer, Sealer, Sealers
    from selfmcp_server.modules.outbox.ledger import FileLedger
    from selfmcp_server.modules.outbox.service import DraftNotPending, OutboxService
    from selfmcp_server.modules.outbox.store import MemoryDraftStore

    sent: list[Any] = []

    class Executor:
        async def execute_draft(self, name: str, args: Any, conn: Any, **_kw: Any
                                ) -> ToolResult:
            sent.append(args)
            return ToolResult.text("delivered")

    clock, inbox, store = FrozenClock(), None, MemoryDraftStore()
    inbox = FakeInbox(clock=clock)
    sealer = FileSealer(Sealer(secrets.token_bytes(32)))
    outbox = OutboxService(store, Sealers(lambda: sealer, {FILE_KEY_ID: sealer}),
                           executor=Executor, clock=clock, allow_cli=True,
                           ledger=FileLedger(tmp_path / "outbox" / "sent"),
                           inbox=lambda: inbox)
    entry = FakeCatalogStore().add_entry("msg", tool_def("send", effect="send"))
    ctx_call = call_context(principal())
    later = await outbox.create_draft(entry, {"text": "after the snapshot"}, ctx_call)
    stuck = await outbox.create_draft(entry, {"text": "sending at backup time"}, ctx_call)
    store.rows[stuck.id].status = "sending"
    done = await outbox.create_draft(entry, {"text": "sent before"}, ctx_call)
    store.rows[done.id].status = "sent"
    # the restored host: a fresh, empty ledger (the send of `later` happened after the
    # snapshot, so its marker is not in the backup)
    outbox.ledger = FileLedger(tmp_path / "fresh" / "outbox" / "sent")
    ctx = SimpleNamespace(services=SimpleNamespace(outbox=outbox), _engine=None)
    res = await svc.close_restored_drafts(ctx)  # type: ignore[arg-type]
    assert sorted(res["closed"]) == sorted([later.id, stuck.id])
    for d in (later, stuck):
        row = store.rows[d.id]
        assert row.status == "failed" and row.result["code"] == "restored"
    assert store.rows[done.id].status == "sent"
    topics = sorted((i.topic, i.body["draft_id"]) for i in inbox.items.values())
    assert topics == sorted([("draft.restored", later.id), ("draft.restored", stuck.id)])
    approval = Approval(method="cli", decided_by="owner", decided_at=clock.now())
    with pytest.raises(DraftNotPending):
        await outbox.approve(later.id, approval)
    assert sent == []  # never reached the upstream
    assert (await svc.close_restored_drafts(ctx))["closed"] == []  # type: ignore[arg-type]

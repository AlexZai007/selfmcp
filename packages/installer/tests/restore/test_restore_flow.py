"""``selfmcp-install restore`` against a scripted remote (ADR 0078): the steps run in
RESTORE_ORDER, secrets only ever travel on stdin, failures name their step."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts.backups import RESTORE_ORDER, TargetError
from selfmcp_installer.restore.flow import (
    HostRestore,
    RestoreFailed,
    RestoreRequest,
    plan_from_answers,
)
from selfmcp_installer.restore.target import parse_repository, round_trips

pytestmark = pytest.mark.m6


@dataclass
class Res:
    ok: bool
    stdout: str = ""
    stderr: str = ""


class FakeRemote:
    user = "selfmcp"

    def __init__(self, *, unlock_ok: bool = True, conn_state: str = "ready") -> None:
        self.calls: list[tuple[str, bytes | None]] = []
        self.unlock_ok, self.conn_state = unlock_ok, conn_state
        self.files: dict[str, bytes] = {}

    async def run(self, command: str, *, check: bool = True, sudo: bool | None = None,
                  input: bytes | None = None, time_limit: float | None = 900) -> Res:
        self.calls.append((command, input))
        out = ""
        if "restore-fetch" in command:
            out = json.dumps({"snapshot": "ab12", "version": "0.1", "head": "0010",
                              "volumes": [{"instance": "u_echo", "name": "state",
                                           "volume": "selfmcp-conn-u_echo-state"}]})
        elif "restore-files" in command:
            out = json.dumps({"placed": ["notes", "outbox_sent"]})
        elif "restore-volumes" in command:
            out = json.dumps({"volumes": ["selfmcp-conn-u_echo-state"]})
        elif "restore-db" in command:
            out = json.dumps({"database": "restored"})
        elif "close-drafts" in command:
            out = json.dumps({"closed": ["d_after_snapshot"]})
        elif "restore-keys" in command:
            out = json.dumps({"vault": "unlocked" if self.unlock_ok else "locked",
                              "service_ready": True, "unlocked_with": "recovery_phrase",
                              "written": ["server.key"], "unchanged": []})
        elif "reinstall-connectors" in command:
            out = json.dumps([{"instance": "u_echo", "state": self.conn_state}])
        elif "--format" in command:
            svc = command.replace(" 2>/dev/null", "").split()[-1]
            out = f"{svc} running healthy" if "State" in command else f"{svc} healthy"
        elif "config --services" in command:
            out = "app\nvaultd\norchestrator\n"
        elif "healthcheck" in command:
            out = "service-ready"
        elif "SELFMCP_PUBLIC_URL" in command:
            out = "SELFMCP_PUBLIC_URL=https://selfmcp.example.org"
        return Res(True, out)

    async def upload(self, local: Path, remote: str) -> None:
        self.files[remote] = local.read_bytes()  # noqa: ASYNC240 - test fake

    async def write_file(self, path: str, data: bytes, *, mode: str = "0644",
                         owner: str = "root:root") -> bool:
        self.files[path] = data
        return True


def request(**kw: Any) -> RestoreRequest:
    plan = plan_from_answers("s3:https://s3.example.org/mine/selfmcp",
                             {"access_key_id": "AKID"},
                             {"secret_access_key": "k" + secrets.token_hex(12)},
                             "r" + secrets.token_hex(12))
    return RestoreRequest(plan=plan, unlock={"recovery_phrase": " ".join(
        f"w{secrets.token_hex(2)}" for _ in range(24))}, **kw)


async def _noop(_s: float) -> None:
    return None


async def test_full_restore_in_order_and_secrets_on_stdin_only() -> None:
    remote, req = FakeRemote(), request()
    report = await HostRestore(remote, req, sleep=_noop).run()
    assert tuple(report.done) == RESTORE_ORDER
    assert report.snapshot == "ab12" and report.volumes == ["selfmcp-conn-u_echo-state"]
    assert report.keys["unlocked_with"] == "recovery_phrase"
    assert report.hostname == "https://selfmcp.example.org"
    secrets_ = [req.plan["restic_password"], req.plan["secrets"]["secret_access_key"],
                req.unlock["recovery_phrase"]]
    for cmd, _stdin in remote.calls:
        for s in secrets_:
            assert s not in cmd
    stdins = b"".join(i or b"" for _, i in remote.calls)
    assert all(s.encode() in stdins for s in secrets_)
    # labelled volume made before the runner fills it; db restore only on the core net
    vol = next(c for c, _ in remote.calls if "docker volume create" in c)
    assert "selfmcp.role=volume" in vol and "selfmcp.instance=u_echo" in vol
    db = next(c for c, _ in remote.calls if "restore-db" in c)
    assert "--network selfmcp_core" in db and "POSTGRES_PASSWORD" not in db.split(
        "docker run")[1]
    files = next(c for c, _ in remote.calls if "restore-files" in c)
    assert "--network none" in files
    # drafts left pending by the snapshot are closed before anything can approve them:
    # after the database is back, before the keys open the vault and before caddy runs
    cmds = [c for c, _ in remote.calls]
    at = next(i for i, c in enumerate(cmds) if "close-drafts" in c)
    assert at > next(i for i, c in enumerate(cmds) if "restore-db" in c)
    assert at < next(i for i, c in enumerate(cmds) if "restore-keys" in c)
    assert at < next(i for i, c in enumerate(cmds) if c.endswith("up -d 2>&1"))
    assert report.drafts_closed == ["d_after_snapshot"]
    assert any("closed" in n for n in report.notes)
    assert any("backup/staging/restore" in n for n in report.notes)


async def test_wrong_secret_stops_at_vault_unlock() -> None:
    remote = FakeRemote(unlock_ok=False)
    h = HostRestore(remote, request(), sleep=_noop)
    with pytest.raises(RestoreFailed) as e:
        await h.run()
    assert e.value.step == "vault_unlock" and "connectors" not in h.report.done


async def test_connector_off_its_pin_is_reported_not_fatal() -> None:
    h = HostRestore(FakeRemote(conn_state="error"), request(), sleep=_noop)
    report = await h.run()
    assert any("u_echo" in n for n in report.notes)


async def test_request_checks(tmp_path: Path) -> None:
    req = request()
    with pytest.raises(ValueError):
        RestoreRequest(plan=req.plan, unlock={}).check()
    with pytest.raises(ValueError):
        RestoreRequest(plan={**req.plan, "restic_password": ""},
                       unlock={"password": "p"}).check()
    ca = tmp_path / "ca.pem"
    ca.write_bytes(b"-----BEGIN CERTIFICATE-----\n")
    remote = FakeRemote()
    await HostRestore(remote, request(cacert=ca), sleep=_noop).run()
    assert remote.files["/opt/selfmcp/backup-ca.pem"].startswith(b"-----BEGIN")


@pytest.mark.parametrize("repo,extra", [
    ("s3:https://s3.example.org/mine/selfmcp", {"access_key_id": "a"}),
    ("s3:https://abc123.r2.cloudflarestorage.com/mine/selfmcp", {"access_key_id": "a"}),
    ("b2:mine:selfmcp", {"key_id": "a"}),
    ("sftp:backup@storage.example.org:/srv/b/selfmcp", {}),
])
def test_repository_round_trips(repo: str, extra: dict[str, str]) -> None:
    assert round_trips(repo, extra)


def test_bad_repository() -> None:
    with pytest.raises(TargetError):
        parse_repository("s3:http://plain.example.org/b/selfmcp")

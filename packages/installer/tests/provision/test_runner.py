"""Runner login paths against an in-process asyncssh server (no Docker, every OS).

First run: the installer key is refused, so the password logs in as root, the admin user
gets the key, and the rest runs over a key session. Re-run: key only, host key known.
Steps are stubbed; the runner's own closures (reconnect, password probe) run for real.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncssh
import pytest

from selfmcp_installer.provision import NeedsUser, ProvisionConfig, StepResult, provision
from selfmcp_installer.provision import steps as st
from selfmcp_installer.ssh import ensure_keypair

PASSWORD = "unit-test-password"
STEP_NAMES = ("preflight", "admin_user", "wait_apt", "base_packages", "unattended_upgrades",
              "docker", "swapfile", "ntp", "reboot", "firewall", "fail2ban", "provider_probe",
              "deploy_files", "images", "validate", "compose_up", "healthz", "hostname_tls",
              "vault_db_role", "stack_running", "owner_bootstrap")


@dataclass
class Bed:
    port: int = 0
    client_key: asyncssh.SSHKey | None = None
    key_authorized: bool = False
    password_on: bool = True
    logins: list[str] = field(default_factory=list)


@pytest.fixture
async def bed(tmp_path: Path) -> AsyncIterator[Bed]:
    b = Bed(client_key=ensure_keypair(tmp_path / "ssh" / "id"))

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username: str) -> bool:
            return True

        def password_auth_supported(self) -> bool:
            return b.password_on

        def kbdint_auth_supported(self) -> bool:
            return False

        def validate_password(self, username: str, password: str) -> bool:
            ok = username == "root" and password == PASSWORD
            if ok:
                b.logins.append("password:root")
            return ok

        def public_key_auth_supported(self) -> bool:
            return True

        def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
            assert b.client_key is not None
            ok = (b.key_authorized and username == "selfmcp"
                  and key.public_data == b.client_key.public_data)
            if ok:
                b.logins.append("key:selfmcp")
            return ok

    def process(proc: asyncssh.SSHServerProcess[str]) -> None:
        proc.exit(0)

    acceptor = await asyncssh.create_server(
        Server, "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        process_factory=process)
    b.port = acceptor.sockets[0].getsockname()[1]
    yield b
    acceptor.close()
    await acceptor.wait_closed()


@pytest.fixture
def stub_steps(monkeypatch: pytest.MonkeyPatch, bed: Bed) -> list[str]:
    calls: list[str] = []

    def stub(name: str) -> Any:
        async def step(ctx: st.StepContext, *args: Any) -> StepResult:
            calls.append(name)
            if name == "admin_user":
                bed.key_authorized = True  # the real step installs the key
            if name == "firewall":
                await args[0]()            # reconnect closure: fresh key login
            return StepResult(name, "ok")
        return step

    async def hardening(ctx: st.StepContext, reconnect: Any, rejected: Any) -> StepResult:
        calls.append("sshd_hardening")
        assert not await rejected()        # live server still offers password
        bed.password_on = False             # what the drop-in + restart achieve
        await reconnect()
        assert await rejected()
        return StepResult("sshd_hardening", "ok")

    async def write_state(ctx: st.StepContext, steps: Any, version: str,
                          server_copy: Any = None) -> StepResult:
        return StepResult("state", "ok")

    async def prepare(ctx: st.StepContext, resolve: Any) -> list[str]:
        calls.append("hostname_prepare")
        return []

    async def container(remote: Any) -> bool:
        return True

    for name in STEP_NAMES:
        monkeypatch.setattr(st, name, stub(name))
    monkeypatch.setattr(st, "sshd_hardening", hardening)
    monkeypatch.setattr(st, "write_state", write_state)
    monkeypatch.setattr(st, "hostname_prepare", prepare)
    monkeypatch.setattr(st, "detect_container", container)
    return calls


def _cfg(cfg_data: dict[str, Any], bed: Bed, **kw: Any) -> ProvisionConfig:
    return ProvisionConfig.model_validate({**cfg_data, "host": "127.0.0.1", "port": bed.port,
                                           "password": PASSWORD, **kw})


async def test_first_run_password_then_key_and_rerun_key_only(
        cfg_data: dict[str, Any], bed: Bed, stub_steps: list[str]) -> None:
    first = await provision(_cfg(cfg_data, bed))
    assert first.login == "password as root, then key as selfmcp"
    assert first.host_key_first_seen and first.host_fingerprint.startswith("SHA256:")
    assert bed.logins[0] == "password:root"
    assert stub_steps[:2] == ["preflight", "admin_user"]      # done in the password session
    assert stub_steps.count("preflight") == 1
    assert "host key: SHA256:" in first.summary() and "first seen" in first.summary()

    stub_steps.clear()
    bed.logins.clear()
    bed.password_on = True  # hardening fake turns it off again
    again = await provision(_cfg(cfg_data, bed, password=None))
    assert again.login == "key as selfmcp"
    assert "password:root" not in bed.logins
    assert not again.host_key_first_seen
    assert again.host_fingerprint == first.host_fingerprint
    assert stub_steps[:2] == ["preflight", "admin_user"]


async def test_key_refused_and_no_password_needs_user(
        cfg_data: dict[str, Any], bed: Bed, stub_steps: list[str]) -> None:
    with pytest.raises(NeedsUser, match="password"):
        await provision(_cfg(cfg_data, bed, password=None))
    assert stub_steps == []

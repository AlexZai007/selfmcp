"""``Host`` and ``SelfmcpHome``: the OS seams of the flow. Windows behaviour runs on any OS
through ``Host(kind="windows")`` with a fake command runner."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from wizard_fakes import FakeRunner, mac_host, token_like, windows_host

from selfmcp_core.connectors.secretscan import secret_value_reason
from selfmcp_installer.contracts.phase import NeedsUser
from selfmcp_installer.daemon import (
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    Completed,
    Host,
    SelfmcpHome,
    decode_output,
    mask_secrets,
)

pytestmark = pytest.mark.m5
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX modes")


def test_windows_home_and_icacls_on_dir_and_file(tmp_path: Path) -> None:
    r = FakeRunner()
    host = windows_host(tmp_path, r)
    home = SelfmcpHome.of(host)
    assert home.root == tmp_path / ".selfmcp"
    assert home.ensure() == []
    grants = [a for a in r.argvs("icacls")]
    assert grants[0] == ["icacls", str(home.root), "/inheritance:r", "/grant:r",
                         "owner:(OI)(CI)F"]
    host.write_private(home.root / "f.json", b"{}")
    last = r.argvs("icacls")[-1]
    assert last[1].endswith(".f.json.tmp") and last[-1] == "owner:F"
    assert (home.root / "f.json").read_bytes() == b"{}"


def test_windows_icacls_failure_is_needs_user(tmp_path: Path) -> None:
    host = windows_host(tmp_path, FakeRunner({("icacls",): Completed(5, b"", b"denied")}))
    with pytest.raises(NeedsUser, match="private to your account"):
        SelfmcpHome.of(host).ensure()


def test_windows_process_and_desktop_commands(tmp_path: Path) -> None:
    py = tmp_path / "python.exe"
    py.write_bytes(b"")
    (tmp_path / "pythonw.exe").write_bytes(b"")
    r = FakeRunner()
    host = windows_host(tmp_path, r, python=str(py))
    assert host.detach_kwargs()["creationflags"] == DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    argv = host.daemon_argv(tmp_path / ".selfmcp", "--no-browser")
    assert argv[0].endswith("pythonw.exe") and argv[1:4] == ["-m", "selfmcp_installer.daemon",
                                                             "--home"]
    assert host.open_url("http://127.0.0.1:9/x")
    assert r.calls[-1][0] == ["rundll32", "url.dll,FileProtocolHandler", "http://127.0.0.1:9/x"]
    assert host.copy_to_clipboard("https://hub.example.test/mcp")
    argv, data = r.calls[-1]
    assert argv[0] == "powershell" and "Set-Clipboard" in argv[-1]
    assert data == b"https://hub.example.test/mcp"
    assert host.os_name == "windows"


def test_macos_commands(tmp_path: Path) -> None:
    r = FakeRunner()
    host = mac_host(tmp_path, r)
    assert host.detach_kwargs()["start_new_session"] is True
    host.open_url("http://127.0.0.1:9/x")
    host.copy_to_clipboard("x")
    assert [a[0] for a, _ in r.calls] == ["open", "pbcopy"]
    assert Host(kind="linux", env={"HOME": str(tmp_path)}).os_name == "macos"


def test_missing_home_variable_is_needs_user() -> None:
    with pytest.raises(NeedsUser, match="USERPROFILE"):
        Host(kind="windows", env={}).home()


@posix_only
def test_posix_owner_only_modes(tmp_path: Path) -> None:
    home = SelfmcpHome.of(mac_host(tmp_path))
    home.ensure()
    assert stat.S_IMODE(home.root.stat().st_mode) == 0o700
    from selfmcp_installer.testing import new_state

    home.save(new_state())
    assert stat.S_IMODE(home.state_path.stat().st_mode) == 0o600
    home.log("hello")
    assert stat.S_IMODE(home.log_path.stat().st_mode) == 0o600


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anyway")
def test_unwritable_home_is_the_sandbox_signal(tmp_path: Path) -> None:
    parent = tmp_path / "home"
    parent.mkdir()
    parent.chmod(0o500)  # like a sandbox: the home folder cannot be written
    try:
        with pytest.raises(NeedsUser, match="sandbox"):
            SelfmcpHome.of(mac_host(parent)).ensure()
    finally:
        parent.chmod(0o700)


def test_sync_root_warning_onedrive_on_windows(tmp_path: Path) -> None:
    od = tmp_path / "OneDrive"
    host = windows_host(tmp_path, env={"OneDrive": str(od)})
    home = SelfmcpHome(od / ".selfmcp", host)
    warnings = home.ensure()
    assert warnings and "onedrive" in warnings[0]
    assert SelfmcpHome.of(windows_host(tmp_path)).ensure() == []


def test_sync_root_warning_icloud_on_macos(tmp_path: Path) -> None:
    root = tmp_path / "Library" / "Mobile Documents" / "x" / ".selfmcp"
    assert "icloud" in SelfmcpHome(root, mac_host(tmp_path)).ensure()[0]


def test_log_masks_secret_words(tmp_path: Path) -> None:
    token = token_like()
    assert secret_value_reason(token) is not None
    home = SelfmcpHome.of(mac_host(tmp_path))
    home.ensure()
    home.log(f"connector token {token} stored")
    text = home.log_path.read_text("utf-8")
    assert token not in text and "«secret»" in text
    assert mask_secrets("/Users/owner/Library/x.json") == "/Users/owner/Library/x.json"


def test_wsl_utf16_output_is_decoded() -> None:
    raw = "Default Version: 2\r\n".encode("utf-16-le")
    assert "Default Version: 2" in decode_output(raw)
    assert decode_output(b"plain") == "plain"


def test_control_requests_are_renamed_not_deleted(tmp_path: Path) -> None:
    home = SelfmcpHome.of(mac_host(tmp_path))
    home.ensure()
    assert not home.take_request("retry")
    home.request("retry")
    assert home.take_request("retry")
    assert not home.take_request("retry")
    assert (home.control / ".retry.taken").exists()


def test_pid_file_and_liveness(tmp_path: Path) -> None:
    home = SelfmcpHome.of(mac_host(tmp_path))
    home.ensure()
    assert not home.daemon_alive()
    home.write_pid(os.getpid())
    assert home.daemon_alive()
    rec = json.loads(home.pid_path.read_text())
    rec["started"] = rec["started"] - 1000  # pid reused by another process
    home.pid_path.write_text(json.dumps(rec))
    assert not home.daemon_alive()


def test_archive_state_keeps_the_old_file(tmp_path: Path) -> None:
    from selfmcp_installer.testing import new_state

    home = SelfmcpHome.of(mac_host(tmp_path))
    home.ensure()
    home.save(new_state())
    dest = home.archive_state()
    assert dest is not None and dest.exists() and not home.state_path.exists()


def test_real_runner_reports_missing_program() -> None:
    from selfmcp_installer.daemon import run_command

    assert run_command(["selfmcp-no-such-program-xyz"]).returncode == 127
    ok = run_command([sys.executable, "-c", "print('hi')"])
    assert ok.returncode == 0 and ok.text().strip() == "hi"


def test_windows_replace_retries_while_a_reader_holds_the_file(tmp_path: Path) -> None:
    """``status --wait`` reading install-state.json makes MoveFileEx fail for a moment."""
    calls: list[int] = []
    waits: list[float] = []

    def flaky(src: Path, dst: Path) -> None:
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(13, "in use")
        os.replace(src, dst)

    host = windows_host(tmp_path, FakeRunner(), replace=flaky, sleep=waits.append)
    target = tmp_path / "s.json"
    host.write_private(target, b"{}")
    assert target.read_bytes() == b"{}" and len(calls) == 3 and len(waits) == 2

    def always(src: Path, dst: Path) -> None:
        raise PermissionError(13, "in use")

    stuck = windows_host(tmp_path, FakeRunner(), replace=always, sleep=waits.append)
    with pytest.raises(PermissionError):
        stuck.write_private(tmp_path / "t.json", b"{}")


def test_posix_replace_does_not_retry(tmp_path: Path) -> None:
    def always(src: Path, dst: Path) -> None:
        raise PermissionError(13, "denied")

    waits: list[float] = []
    host = mac_host(tmp_path, replace=always, sleep=waits.append)
    with pytest.raises(PermissionError):
        host.write_private(tmp_path / "x.json", b"{}")
    assert waits == []

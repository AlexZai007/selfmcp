"""System seams: atomic writes, owner-only files on both OSes, the real runner."""

from __future__ import annotations

import os
import stat
import sys

import pytest
from wsmigrate_fakes import RecordingRunner

from selfmcp_installer.clients.system import (
    CommandResult,
    SubprocessRunner,
    atomic_write,
    private_dir,
    write_private_file,
)

pytestmark = pytest.mark.m5


def test_atomic_write_keeps_mode_and_leaves_no_temp(tmp_path):
    p = tmp_path / "c.json"
    p.write_text("{}")
    os.chmod(p, 0o640)
    atomic_write(p, '{"a": 1}\n')
    assert p.read_text() == '{"a": 1}\n'
    if os.name != "nt":
        assert stat.S_IMODE(p.stat().st_mode) == 0o640
    assert [x.name for x in tmp_path.iterdir()] == ["c.json"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_private_dir_and_file_posix(tmp_path):
    d = private_dir(tmp_path / "a" / "b", "macos", RecordingRunner())
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    write_private_file(d / "t", "x", "macos", RecordingRunner())
    assert stat.S_IMODE((d / "t").stat().st_mode) == 0o600
    write_private_file(d / "t", "y", "macos", RecordingRunner())  # replace in place
    assert (d / "t").read_text() == "y"


def test_windows_branch_sets_owner_only_acl_before_writing(tmp_path):
    seen = []

    def hook(argv):
        seen.append((argv, os.path.getsize(argv[1]) if os.path.isfile(argv[1]) else None))
        return None

    r = RecordingRunner(hooks=[hook])
    private_dir(tmp_path / "w", "windows", r, user=lambda: "sam")
    write_private_file(tmp_path / "w" / "token", "secret-ish", "windows", r,
                       user=lambda: "sam")
    assert [a[0][:4] for a in seen] == [("icacls", str(tmp_path / "w"), "/inheritance:r",
                                         "/grant:r")] * 1 + [seen[1][0][:4]]
    assert seen[1][0][-1] == "sam:F" and seen[1][1] == 0  # ACL set on the empty file
    assert (tmp_path / "w" / "token").read_text() == "secret-ish"


def test_windows_acl_failure_raises(tmp_path):
    r = RecordingRunner(results={("icacls",): CommandResult(5, "", "denied")})
    with pytest.raises(PermissionError, match="owner-only"):
        private_dir(tmp_path / "w", "windows", r, user=lambda: "sam")


def test_subprocess_runner():
    r = SubprocessRunner()
    res = r.run([sys.executable, "-c", "print('ok')"])
    assert res.ok and res.stdout.strip() == "ok"
    assert r.run(["/nonexistent/program-xyz"]).returncode == 127
    assert r.which("definitely-not-a-program-xyz") is None

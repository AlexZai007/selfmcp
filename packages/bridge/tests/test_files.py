"""Config files written by the bridge before the MCP starts (ADR 0100)."""

from __future__ import annotations

import base64
import json
import os
import stat
from pathlib import Path

import pytest

from selfmcp_bridge.core import Bridge, Config, write_files


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def test_files_are_written_read_only_and_never_passed_to_the_mcp(tmp_path: Path,
                                                                  monkeypatch) -> None:
    env = {"SELFMCP_BRIDGE_FILE_0": json.dumps({"p": "/config/accounts.json",
                                                "b": _b64('{"a": 1}')}),
           "SELFMCP_BRIDGE_FILE_1": json.dumps({"p": "/config/sub/k.pem", "b": _b64("K")})}
    cfg = Config.from_env(["true"], env)
    assert cfg.files == [("/config/accounts.json", _b64('{"a": 1}')),
                         ("/config/sub/k.pem", _b64("K"))]
    write_files(cfg.files, root=str(tmp_path))
    assert (tmp_path / "accounts.json").read_text() == '{"a": 1}'
    assert (tmp_path / "sub" / "k.pem").read_text() == "K"
    assert stat.S_IMODE(os.stat(tmp_path / "accounts.json").st_mode) == 0o440
    monkeypatch.setattr(os, "environ", {**env, "PATH": "/bin"})
    assert set(Bridge(cfg).child_env()) == {"PATH", "SELFMCP_BRIDGE_URL"}


@pytest.mark.parametrize("path", ["/etc/passwd", "/config/../x", "/config/", "relative"])
def test_paths_outside_the_files_folder_are_refused(tmp_path: Path, path: str) -> None:
    with pytest.raises(SystemExit):
        write_files([(path, _b64("x"))], root=str(tmp_path))

"""`selfmcp export` / `selfmcp import` command surface: secrets never as arguments."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from selfmcp_core.settings import Settings
from selfmcp_server.cli import build_cli

pytestmark = pytest.mark.m6


def _cli(tmp_path: Path):  # type: ignore[no-untyped-def]
    return build_cli(Settings(env="test", data_dir=tmp_path), load_modules=False)


def test_commands_exist_and_take_no_secret_options(tmp_path: Path) -> None:
    r = CliRunner()
    for cmd in ("export", "import"):
        out = r.invoke(_cli(tmp_path), [cmd, "--help"])
        assert out.exit_code == 0, out.output
        assert "--phrase" not in out.output and "--password " not in out.output.replace(
            "--password  ", "")


def test_missing_phrase_is_a_usage_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                         ) -> None:
    monkeypatch.delenv("SELFMCP_RECOVERY_PHRASE", raising=False)
    out = CliRunner().invoke(_cli(tmp_path), ["export", "--out", str(tmp_path / "x")])
    assert out.exit_code == 2 and "recovery phrase is required" in out.output
    out = CliRunner().invoke(_cli(tmp_path), ["import", str(tmp_path / "x")])
    assert out.exit_code == 2


def test_bad_archive_is_a_plain_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_vaultd.crypto import new_recovery_phrase

    monkeypatch.setenv("SELFMCP_RECOVERY_PHRASE", new_recovery_phrase())
    bad = tmp_path / "bad.selfmcp"
    bad.write_bytes(b"PK\x03\x04 not ours")
    out = CliRunner().invoke(_cli(tmp_path), ["import", str(bad)])
    assert out.exit_code == 1 and "not a SelfMCP export" in out.output
    assert out.exception is None or isinstance(out.exception, SystemExit)

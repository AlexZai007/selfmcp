"""Report-only dry run (ADR 0094): counts and suggestions on both synthetic homes, no
planted value in the report, nothing written but the report file."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from selfmcp_installer import cli
from selfmcp_installer.daemon import Host
from selfmcp_installer.dryrun.report import (
    HEADER,
    ValueInReport,
    check_no_values,
    dry_run,
    render,
    write_report,
)
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.testing import materialize

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wsmigrate_fakes import repo_catalog

pytestmark = pytest.mark.m5


@pytest.fixture(scope="module", params=["macos", "windows"])
def run(request, tmp_path_factory):
    fx = materialize(request.param, tmp_path_factory.mktemp(request.param) / "fx",
                     images=False)
    reader = HostReader(os=fx.os, placeholder=fx.is_placeholder)
    dr = dry_run(fx.os, fx.env, catalog=repo_catalog(), reader=reader)
    return fx, dr, render(dr)


def _tree(root: Path) -> dict[str, float]:
    return {str(p): p.stat().st_mtime for p in root.rglob("*")}


def test_report_has_every_group(run) -> None:
    _fx, dr, text = run
    assert text.startswith(HEADER)
    for heading in ("## Obsidian vaults:", "## AI app content", "## MCP servers:",
                    "## Secrets in notes and settings", "## Not read"):
        assert heading in text
    assert f"## Obsidian vaults: {len(dr.scan.of('obsidian_vault'))}" in text
    assert f"## MCP servers: {len(dr.migration.items)}" in text
    for it in dr.migration.items:
        assert f"| {it.name} |" in text
    assert dr.migration.items, "the fixture has MCP entries"
    assert sum(dr.vault_by_file.values()) > 0


def test_no_planted_or_bait_value_and_no_transcripts(run) -> None:
    fx, dr, text = run
    for value in [*fx.values.values(), *fx.bait.values()]:
        if len(value) >= 6:
            assert value not in text
    for s in dr.migration.vault_secrets():
        assert s.value.get_secret_value() not in text
    assert ".jsonl" not in "".join(dr.vault_by_file)
    assert not any(f.kind == "excluded" and f.payload.get("rel") for f in dr.scan.findings)


def test_value_gate_refuses(run) -> None:
    _fx, dr, text = run
    secrets = dr.migration.vault_secrets()
    assert secrets
    with pytest.raises(ValueInReport):
        check_no_values(text + secrets[0].value.get_secret_value(), dr)


def test_write_report_never_replaces_another_file(tmp_path) -> None:
    other = tmp_path / "notes.md"
    other.write_text("my own notes\n")
    with pytest.raises(FileExistsError):
        write_report(other, HEADER + "\n")
    assert other.read_text() == "my own notes\n"
    out = tmp_path / "r" / "report.md"
    write_report(out, HEADER + "\nfirst\n")
    write_report(out, HEADER + "\nsecond\n")
    assert out.read_text().endswith("second\n")


def test_cli_writes_only_the_report(tmp_path, monkeypatch) -> None:
    fx = materialize("macos", tmp_path / "fx", images=False)
    host = Host(kind="macos", env=fx.env)
    monkeypatch.setattr(cli, "host_factory", lambda: host)
    before = _tree(fx.root)
    out = tmp_path / "build" / "report.md"
    res = CliRunner().invoke(cli.app, ["dry-run", "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert res.output.startswith("DONE: report in")
    assert out.read_text().startswith(HEADER)
    assert _tree(fx.root) == before  # nothing created or changed in the home

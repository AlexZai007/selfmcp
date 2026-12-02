"""``selfmcp-eval`` CLI commands that need no client and no hub."""

from __future__ import annotations

import json
import re
from pathlib import Path

from typer.testing import CliRunner

from selfmcp_eval.cli import app, hub_commands
from selfmcp_eval.fixture.catalog import build_catalog

ROOT = Path(__file__).resolve().parents[3]
SCEN = str(ROOT / "tests" / "eval" / "scenarios")
runner = CliRunner()


def test_scenarios_command_lists_all() -> None:
    res = runner.invoke(app, ["scenarios", "--scenarios-dir", SCEN, "--suite", "m1"])
    assert res.exit_code == 0, res.output
    assert "discovery-video-en[en]" in res.output and "15 scenarios" in res.output


def test_run_dry_run_writes_report(tmp_path: Path) -> None:
    res = runner.invoke(app, ["run", "--dry-run", "--arm", "both", "--runs", "1",
                              "--server", "http://127.0.0.1:9/mcp", "--scenarios-dir", SCEN,
                              "--scenario", "send-chat-en", "--out", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert "claude-code\thub\tsend-chat-en[en]\t#1" in res.output
    data = json.loads((tmp_path / "eval-report.json").read_text())
    assert {r["skipped"] for r in data["runs"]} == {"dry run"} and len(data["runs"]) == 2


def test_run_config_error_exit_code(tmp_path: Path) -> None:
    res = runner.invoke(app, ["run", "--arm", "hub", "--scenarios-dir", SCEN,
                              "--out", str(tmp_path)], env={"SELFMCP_URL": ""})
    assert res.exit_code == 2


def test_hub_commands_declare_effects_and_slow_tool() -> None:
    lines = hub_commands(build_catalog(), "http://127.0.0.1:8766/")
    assert len(lines) == len(build_catalog().services)
    chat = next(x for x in lines if "--ns chat " in x)
    assert "--read list_channels" in chat
    assert "--url http://127.0.0.1:8766/chat/mcp" in chat
    assert "--long-running export_reel" in next(x for x in lines if "--ns render " in x)
    plain = hub_commands(build_catalog(), "http://h:1", effects=False)
    assert all("--read" not in x and "--send" not in x for x in plain)
    for svc in build_catalog().services:  # gateway rule: 1-12 chars [a-z0-9]
        assert re.fullmatch(r"[a-z0-9]{1,12}", svc.namespace), svc.namespace


def test_hub_commands_leave_send_tools_unclassified() -> None:
    from selfmcp_eval.fixture.catalog import SEND_TOOLS

    lines = hub_commands(build_catalog(), "http://h:1")
    for canonical in SEND_TOOLS:
        ns, name = canonical.split("__", 1)
        line = next(x for x in lines if f"--ns {ns} " in x)
        for flag in ("--read", "--write", "--send"):
            assert f"{flag} {name}" not in line.split(" --url ")[1], (flag, canonical)
    assert all("--send" not in x for x in lines)
    declared = hub_commands(build_catalog(), "http://h:1", declare_sends=True)
    assert "--send post_message" in next(x for x in declared if "--ns chat " in x)


def test_fixture_serve_refuses_open_control_off_loopback() -> None:
    res = runner.invoke(app, ["fixture", "serve", "--host", "0.0.0.0"],
                        env={"SELFMCP_EVAL_CONTROL_TOKEN": ""})
    assert res.exit_code == 2 and "control-token" in res.output


def test_run_fails_when_requested_client_skipped(tmp_path: Path) -> None:
    args = ["run", "--client", "codex", "--codex-bin", str(tmp_path / "nope"), "--arm",
            "baseline", "--runs", "1", "--scenarios-dir", SCEN, "--scenario",
            "discovery-video-en", "--no-context-tax", "--out", str(tmp_path)]
    assert runner.invoke(app, args).exit_code == 3
    assert runner.invoke(app, [*args, "--allow-skip"]).exit_code == 0


def test_effects_command() -> None:
    res = runner.invoke(app, ["fixture", "effects"])
    assert res.exit_code == 0
    assert "post_message" in json.loads(res.output)["chat"]["send"]


def test_install_profile_keeps_existing(tmp_path: Path) -> None:
    res = runner.invoke(app, ["fixture", "install-profile", "--data-dir", str(tmp_path)])
    assert res.exit_code == 0, res.output
    profile = tmp_path / "profile" / "PROFILE.md"
    assert "Biscuit" in profile.read_text() and "Porto" in profile.read_text()
    assert (tmp_path / "profile" / "skills" / "weekly-review.md").is_file()
    profile.write_text("owner edits")
    again = runner.invoke(app, ["fixture", "install-profile", "--data-dir", str(tmp_path)])
    assert again.exit_code == 2
    forced = runner.invoke(app, ["fixture", "install-profile", "--data-dir", str(tmp_path),
                                 "--force"])
    assert forced.exit_code == 0
    backups = list(tmp_path.glob("profile.bak-*"))
    assert len(backups) == 1 and (backups[0] / "PROFILE.md").read_text() == "owner edits"

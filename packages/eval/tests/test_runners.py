"""Runner commands/configs and token helpers (no real client is started)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from selfmcp_eval.harness import EvalConfig, EvalConfigError, Harness
from selfmcp_eval.runners import ClaudeCodeRunner, CodexRunner, McpServer, RunSpec
from selfmcp_eval.tokens import CliTokenMinter, TokenError, parse_token_output

ROOT = Path(__file__).resolve().parents[3]
SECRET = "smcp_st_" + "A" * 40


def spec(tmp_path: Path) -> RunSpec:
    return RunSpec("c[en]", "hub", "make a video",
                   [McpServer("self", "http://127.0.0.1:8000/mcp",
                              {"Authorization": f"Bearer {SECRET}"})],
                   tmp_path, model="sonnet", max_budget_usd=0.5)


def test_claude_command_isolated_and_no_secret_on_argv(tmp_path: Path) -> None:
    r = ClaudeCodeRunner(bin_path="claude-does-not-exist")
    r.bin = "claude"
    s = spec(tmp_path)
    cmd = r.command(s, tmp_path / "cfg.json")
    joined = " ".join(cmd)
    assert SECRET not in joined
    for flag in ("--strict-mcp-config", "--output-format", "stream-json", "--verbose",
                 "--no-session-persistence", "--tools"):
        assert flag in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__self,ToolSearch"
    assert cmd[cmd.index("--tools") + 1] == "ToolSearch"  # tool-search-on keeps ToolSearch
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    cfg = r.mcp_config(s)
    assert cfg == {"mcpServers": {"self": {"type": "http", "url": "http://127.0.0.1:8000/mcp",
                                           "headers": {"Authorization": f"Bearer {SECRET}"}}}}
    assert "ENABLE_TOOL_SEARCH" not in r.env()
    off = ClaudeCodeRunner(tool_search=False, config_dir="/x")
    assert off.env()["ENABLE_TOOL_SEARCH"] == "false" and off.variant() == "tool-search-off"
    assert off.env()["CLAUDE_CONFIG_DIR"] == "/x"
    off.bin = "claude"
    off_cmd = off.command(s, tmp_path / "c.json")
    assert off_cmd[off_cmd.index("--tools") + 1] == ""
    assert off_cmd[off_cmd.index("--allowedTools") + 1] == "mcp__self"
    bare = ClaudeCodeRunner(bare=True)
    bare.bin = "claude"
    assert "--bare" in bare.command(s, tmp_path / "c.json")


def test_codex_config_uses_env_var_for_token(tmp_path: Path) -> None:
    r = CodexRunner(bin_path="codex-does-not-exist")
    text, env = r.config_toml(spec(tmp_path))
    assert SECRET not in text
    cfg = tomllib.loads(text)
    srv = cfg["mcp_servers"]["self"]
    # no override: the long-job scenario must face Codex's real 60 s default (A5)
    assert srv["url"].endswith("/mcp") and "tool_timeout_sec" not in srv
    assert env[srv["bearer_token_env_var"]] == SECRET
    with pytest.raises(ValueError):
        r.config_toml(RunSpec("c", "hub", "p", [McpServer("bad name", "http://x")], tmp_path))


def _init(tools: list[str]) -> list[str]:
    return [json.dumps({"type": "system", "subtype": "init", "tools": tools,
                        "mcp_servers": [{"name": "self", "status": "connected"}]})]


def test_tool_search_variant_is_checked_against_init_event() -> None:
    from selfmcp_eval.transcripts import parse_claude_stream

    mcp = [f"mcp__self__t{i}" for i in range(300)]
    on, off = ClaudeCodeRunner(tool_search=True), ClaudeCodeRunner(tool_search=False)
    assert on.check_variant(parse_claude_stream(_init(["ToolSearch", *mcp]))) == (True, None)
    present, invalid = on.check_variant(parse_claude_stream(_init(mcp)))
    assert present is False and invalid and "not offered" in invalid
    assert off.check_variant(parse_claude_stream(_init(mcp))) == (False, None)
    assert off.check_variant(parse_claude_stream(_init(["ToolSearch"])))[1]
    assert on.check_variant(parse_claude_stream([])) == (None, None)  # no init: unknown


async def test_claude_run_marks_invalid_and_writes_private_config(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import stat
    import sys

    fake = tmp_path / "fake.py"
    fake.write_text(
        "import json, os, stat, sys\n"
        "a = sys.argv\n"
        "mode = stat.S_IMODE(os.stat(a[a.index('--mcp-config') + 1]).st_mode)\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'tools': []}))\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': oct(mode)}))\n")
    r = ClaudeCodeRunner(launcher=[sys.executable, str(fake)], tool_search=True)
    out = await r.run(spec(tmp_path / "w"))
    assert out.tool_search_present is False and out.invalid
    if os.name == "posix":
        assert out.transcript.final_text == oct(stat.S_IRUSR | stat.S_IWUSR)
    assert not (tmp_path / "w" / "mcp-config.json").exists()


def test_codex_auth_write_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    user, temp = tmp_path / "user", tmp_path / "tmp"
    user.mkdir()
    temp.mkdir()
    (user / "auth.json").write_text('{"refresh": "old"}')
    r = CodexRunner(bin_path="nope", user_home=user)
    assert r.auth_mode().startswith("login")
    original = r._copy_auth(temp)
    assert original is not None
    assert not r.write_back_auth(temp, original)  # unchanged: nothing written
    (temp / "auth.json").write_text('{"refresh": "rotated"}')
    assert r.write_back_auth(temp, original)
    assert (user / "auth.json").read_text() == '{"refresh": "rotated"}'
    # refreshed elsewhere meanwhile: keep the user's file
    (user / "auth.json").write_text('{"refresh": "theirs"}')
    (temp / "auth.json").write_text('{"refresh": "ours"}')
    assert not r.write_back_auth(temp, original)
    assert (user / "auth.json").read_text() == '{"refresh": "theirs"}'
    monkeypatch.setenv("CODEX_API_KEY", "test-key")
    assert r.auth_mode() == "api-key" and r._copy_auth(tmp_path / "x") is None


async def test_missing_codex_is_skipped(tmp_path: Path) -> None:
    r = CodexRunner(bin_path=str(tmp_path / "nope"))
    ok, why = r.available()
    assert not ok and "codex" in why
    out = await r.run(spec(tmp_path))
    assert out.error and out.error.startswith("skipped")


def test_token_output_parsing() -> None:
    assert parse_token_output(f"Token (shown once):\n{SECRET}\n") == SECRET
    assert parse_token_output("x\nabcdefghijklmnopqrstuvwxyz0123\n") == (
        "abcdefghijklmnopqrstuvwxyz0123")
    with pytest.raises(TokenError):
        parse_token_output("error: no such command\n")
    argv = CliTokenMinter("uv run selfmcp").argv(label="l", mode="full", eval_run_id="r1")
    assert argv[:5] == ["uv", "run", "selfmcp", "token", "create"]
    assert argv[argv.index("--eval-run-id") + 1] == "r1"


def test_hub_arm_requires_server_and_fixture() -> None:
    with pytest.raises(EvalConfigError):
        Harness(EvalConfig(arms=["hub"]))._validate()
    with pytest.raises(EvalConfigError):
        Harness(EvalConfig(arms=["hub"], server_url="http://127.0.0.1:1/mcp"))._validate()


async def test_dry_run_and_skipped_codex(tmp_path: Path) -> None:
    cfg = EvalConfig(clients=["codex"], arms=["baseline"], runs=2, codex_bin=str(tmp_path / "x"),
                     scenarios_dir=ROOT / "tests" / "eval" / "scenarios", out_dir=tmp_path,
                     only=["discovery-video-en", "profile-dog-en"], measure_context=False)
    rep = await Harness(cfg).run()
    # profile scenarios are hub-only, so only the video case x 2 runs is planned
    assert [r.skipped for r in rep.runs] == ["codex CLI not found on PATH"] * 2
    assert any("codex: skipped" in n for n in rep.notes)
    assert rep.groups == {}
    json.dumps(rep.to_json(), default=str)

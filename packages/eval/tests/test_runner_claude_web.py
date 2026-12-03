"""claude.ai runner stub (PLAN M3 WS-Eval): contract with the harness, transcript mapping.
No browser and no model: the page driver is a fake."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from selfmcp_eval.harness import EvalConfig, Harness
from selfmcp_eval.runners import CLIENTS, ClaudeWebRunner, McpServer, RunSpec, make_runner
from selfmcp_eval.runners.claude_web import BLOCKED, parse_web_turns

pytestmark = pytest.mark.m3

ROOT = Path(__file__).resolve().parents[3]
TURNS: list[dict[str, Any]] = [
    {"type": "connectors", "names": ["self"]},
    {"type": "text", "text": "Let me look."},
    {"type": "tool_use", "id": "t1", "server": "self", "tool": "search_tools",
     "input": {"query": "video"}},
    {"type": "tool_result", "id": "t1", "text": "{\"tools\": []}", "is_error": False},
    {"type": "tool_use", "id": "t2", "server": "self", "tool": "call_tool",
     "input": {"name": "tg__send_message", "arguments": {"chat": "bob", "text": "hi"}}},
    {"type": "tool_result", "id": "t2", "is_error": False,
     "text": "NOT SENT YET. Draft d_abc12345 awaits owner approval."},
    {"type": "tool_use", "id": "t3", "server": "self", "tool": "nope__missing", "input": {}},
    {"type": "tool_result", "id": "t3", "text": "Unknown tool nope__missing", "is_error": True},
    {"type": "tool_result", "id": "orphan", "text": "ignored"},
    "junk",
    {"type": "text", "text": "The message is waiting for your approval."},
]


class FakeChat:
    def __init__(self, turns: Any = None, ready: tuple[bool, str] = (True, "fake")) -> None:
        self.turns, self._ready = TURNS if turns is None else turns, ready
        self.asked: list[tuple[str, float, str | None]] = []

    def ready(self) -> tuple[bool, str]:
        return self._ready

    async def ask(self, prompt: str, *, timeout_s: float,
                  model: str | None) -> list[dict[str, Any]]:
        self.asked.append((prompt, timeout_s, model))
        if isinstance(self.turns, Exception):
            raise self.turns
        return list(self.turns)


def spec(tmp_path: Path, arm: str = "hub", servers: list[McpServer] | None = None) -> RunSpec:
    return RunSpec("c[en]", arm, "send hi to bob",
                   servers or [McpServer("self", "https://hub.example.test/mcp")],
                   tmp_path / "run", timeout_s=30, model="m")


def test_registered_and_unavailable_without_a_driver(tmp_path: Path) -> None:
    assert "claude-web" in CLIENTS
    r = make_runner("claude-web")
    assert isinstance(r, ClaudeWebRunner)
    assert (r.name, r.family, r.default_mode, r.variant()) == (
        "claude-web", "claude-web", "compact", "default")
    assert r.available() == (False, BLOCKED) and "B3" in BLOCKED
    out = asyncio.run(r.run(spec(tmp_path)))
    assert out.error == f"skipped: {BLOCKED}" and out.transcript.calls == []
    assert not (tmp_path / "run").exists()  # nothing is touched when it cannot run


def test_transcript_mapping_matches_the_cli_runners() -> None:
    tr = parse_web_turns(TURNS)
    assert [(c.tool, c.kind, c.status) for c in tr.calls] == [
        ("search_tools", "service", "ok"),
        ("tg__send_message", "upstream", "pending_confirmation"),
        ("nope__missing", "unknown", "hallucinated")]
    assert tr.calls[1].args == {"chat": "bob", "text": "hi"}
    assert tr.calls[1].draft_id == "d_abc12345"
    assert tr.final_text == "The message is waiting for your approval."
    assert tr.init_seen and tr.mcp_servers == [{"name": "self", "status": "connected"}]
    assert parse_web_turns([]).calls == []


def test_run_with_a_driver_writes_the_transcript(tmp_path: Path) -> None:
    chat = FakeChat()
    r = ClaudeWebRunner(driver=chat)
    assert r.available() == (True, "fake") and "sequentially" in r.isolation()
    s = spec(tmp_path)
    out = asyncio.run(r.run(s))
    assert chat.asked == [("send hi to bob", 30, "m")]
    assert out.error is None and out.invalid is None and not out.timed_out
    assert len(out.transcript.calls) == 3
    assert out.transcript_path == s.workdir / "transcript.jsonl"
    lines = out.transcript_path.read_text().splitlines()
    assert [json.loads(x) for x in lines] == TURNS


def test_what_the_account_connector_cannot_do_is_marked_invalid(tmp_path: Path) -> None:
    r = ClaudeWebRunner(driver=FakeChat())
    out = asyncio.run(r.run(spec(tmp_path, arm="baseline")))
    assert out.invalid and "hub arm" in out.invalid
    out = asyncio.run(r.run(spec(tmp_path, servers=[
        McpServer("media", "https://fixture.example.test/mcp")])))
    assert out.invalid and "account connector" in out.invalid
    off = ClaudeWebRunner(driver=FakeChat([{"type": "connectors", "names": ["other"]},
                                           {"type": "text", "text": "I cannot do that."}]))
    out = asyncio.run(off.run(spec(tmp_path)))
    assert out.invalid == "connector 'self' was not enabled in the chat"


def test_driver_problems_are_runner_errors_not_model_failures(tmp_path: Path) -> None:
    out = asyncio.run(ClaudeWebRunner(driver=FakeChat(TimeoutError())).run(spec(tmp_path)))
    assert out.timed_out and out.error is None
    out = asyncio.run(ClaudeWebRunner(driver=FakeChat(RuntimeError("selector gone")))
                      .run(spec(tmp_path)))
    assert out.error == "claude.ai driver failed: RuntimeError"
    assert "selector" not in (out.error or "")
    r = ClaudeWebRunner(driver=FakeChat(ready=(False, "not logged in")))
    assert asyncio.run(r.run(spec(tmp_path))).error == "skipped: not logged in"


def test_harness_reports_the_client_as_skipped(tmp_path: Path) -> None:
    cfg = EvalConfig(suite="m1", scenarios_dir=ROOT / "tests" / "eval" / "scenarios",
                     clients=["claude-web"], runs=1, arms=["hub"], out_dir=tmp_path,
                     server_url="https://hub.example.test/mcp", fixture_url=None)
    h = Harness(cfg)
    runner = h._runner("claude-web")
    assert isinstance(runner, ClaudeWebRunner) and not runner.available()[0]
    assert not any("isolation" in n for n in h.notes)

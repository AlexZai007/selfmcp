"""Client runners: Claude Code (``claude -p``), Codex (``codex exec``) and the claude.ai
stub (``claude_web``, no driver yet: always skipped, B3)."""

from __future__ import annotations

from selfmcp_eval.runners.base import McpServer, Runner, RunnerOutput, RunSpec
from selfmcp_eval.runners.claude_code import ClaudeCodeRunner
from selfmcp_eval.runners.claude_web import ClaudeWebRunner
from selfmcp_eval.runners.codex import CodexRunner

CLIENTS = ("claude-code", "codex", "claude-web")


def make_runner(client: str, **kw: object) -> Runner:
    if client == "claude-code":
        return ClaudeCodeRunner(**kw)  # type: ignore[arg-type]
    if client == "codex":
        return CodexRunner(**kw)  # type: ignore[arg-type]
    if client == "claude-web":
        return ClaudeWebRunner(**kw)  # type: ignore[arg-type]
    raise ValueError(f"unknown client {client!r}; expected one of {CLIENTS}")


__all__ = ["CLIENTS", "ClaudeCodeRunner", "ClaudeWebRunner", "CodexRunner", "McpServer",
           "RunSpec", "Runner", "RunnerOutput", "make_runner"]

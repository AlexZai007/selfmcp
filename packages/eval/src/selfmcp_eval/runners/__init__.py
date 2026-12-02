"""Client runners: Claude Code (``claude -p``) and Codex (``codex exec``)."""

from __future__ import annotations

from selfmcp_eval.runners.base import McpServer, Runner, RunnerOutput, RunSpec
from selfmcp_eval.runners.claude_code import ClaudeCodeRunner
from selfmcp_eval.runners.codex import CodexRunner

CLIENTS = ("claude-code", "codex")


def make_runner(client: str, **kw: object) -> Runner:
    if client == "claude-code":
        return ClaudeCodeRunner(**kw)  # type: ignore[arg-type]
    if client == "codex":
        return CodexRunner(**kw)  # type: ignore[arg-type]
    raise ValueError(f"unknown client {client!r}; expected one of {CLIENTS}")


__all__ = ["CLIENTS", "ClaudeCodeRunner", "CodexRunner", "McpServer", "RunSpec", "Runner",
           "RunnerOutput", "make_runner"]

"""Claude Code headless runner: ``claude -p --output-format stream-json``.

Isolation: ``--strict-mcp-config`` (only our servers); the only built-in tool is
``ToolSearch`` in the ``tool-search-on`` variant (``--tools ToolSearch``) and none in
``tool-search-off`` (``--tools ""`` + ``ENABLE_TOOL_SEARCH=false``, ARCH §17.4), so the model
can only act through MCP; ``--setting-sources project`` with an empty working dir (no user
hooks/settings); no session persistence. The bearer token is written to a per-run MCP config
file (mode 0600, never on the command line) which is deleted after the run.

Validity: the ``init`` event lists the tools the client really offered. A run whose
ToolSearch presence does not match its variant is marked invalid (``RunnerOutput.invalid``).

The user's own memory (``~/.claude/CLAUDE.md``) is still loaded unless ``bare=True``
(``--bare``: needs ``ANTHROPIC_API_KEY``) or ``config_dir`` points to a logged-in,
otherwise empty Claude config dir (``CLAUDE_CONFIG_DIR``). The report says which.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

from selfmcp_eval.runners.base import (
    RunnerOutput,
    RunSpec,
    resolve_bin,
    run_process,
    write_private,
)
from selfmcp_eval.transcripts import Transcript, parse_claude_stream

TOOL_SEARCH = "ToolSearch"


class ClaudeCodeRunner:
    name = "claude-code"
    family = "claude-code"
    default_mode = "full"

    def __init__(self, *, bin_path: str | None = None, tool_search: bool = True,
                 extra_args: list[str] | None = None, bare: bool = False,
                 config_dir: str | None = None, launcher: list[str] | None = None) -> None:
        # ``launcher`` replaces the binary with an argv prefix (tests use a fake client).
        self.launcher = list(launcher) if launcher else None
        self.bin = self.launcher[0] if self.launcher else resolve_bin("claude", bin_path)
        self.tool_search = tool_search
        self.bare = bare
        self.config_dir = config_dir
        self.extra_args = list(extra_args or [])

    def available(self) -> tuple[bool, str]:
        if not self.bin:
            return False, "claude CLI not found on PATH"
        return True, self.bin

    def isolation(self) -> str:
        if self.bare:
            return "bare (no user memory, API key auth)"
        if self.config_dir:
            return "separate CLAUDE_CONFIG_DIR"
        return "user memory (CLAUDE.md) loaded: not isolated"

    def variant(self) -> str:
        return "tool-search-on" if self.tool_search else "tool-search-off"

    def mcp_config(self, spec: RunSpec) -> dict[str, object]:
        servers: dict[str, object] = {}
        for s in spec.servers:
            entry: dict[str, object] = {"type": "http", "url": s.url}
            if s.headers:
                entry["headers"] = dict(s.headers)
            servers[s.name] = entry
        return {"mcpServers": servers}

    def command(self, spec: RunSpec, config_path: Path) -> list[str]:
        assert self.bin is not None
        cmd = [
            *(self.launcher or [self.bin]), "-p", spec.prompt,
            "--output-format", "stream-json", "--verbose",
            "--mcp-config", str(config_path), "--strict-mcp-config",
            "--allowedTools", ",".join([*(f"mcp__{s.name}" for s in spec.servers),
                                        *([TOOL_SEARCH] if self.tool_search else [])]),
            "--tools", TOOL_SEARCH if self.tool_search else "",
            "--setting-sources", "project",
            "--no-session-persistence",
            "--disable-slash-commands",
        ]
        if self.bare:
            cmd.append("--bare")
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.max_budget_usd:
            cmd += ["--max-budget-usd", f"{spec.max_budget_usd:.2f}"]
        return cmd + self.extra_args

    def env(self) -> dict[str, str]:
        env = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        if not self.tool_search:
            env["ENABLE_TOOL_SEARCH"] = "false"
        if self.config_dir:
            env["CLAUDE_CONFIG_DIR"] = self.config_dir
        return env

    async def run(self, spec: RunSpec) -> RunnerOutput:
        ok, why = self.available()
        if not ok:
            return RunnerOutput(Transcript(), error=f"skipped: {why}")
        spec.workdir.mkdir(parents=True, exist_ok=True)
        config_path = spec.workdir / "mcp-config.json"
        write_private(config_path, json.dumps(self.mcp_config(spec)))
        cmd = self.command(spec, config_path)
        out_path = spec.workdir / "transcript.jsonl"
        try:
            lines, timed_out, code, err = await run_process(
                cmd, cwd=spec.workdir, env=self.env(), timeout_s=spec.timeout_s,
                out_path=out_path)
        finally:
            with contextlib.suppress(OSError):
                config_path.unlink()
        tr = parse_claude_stream(lines)
        error = None
        if not lines and not timed_out:
            error = f"claude exited {code} without output: {err.strip()[:300]}"
        present, invalid = self.check_variant(tr)
        return RunnerOutput(tr, timed_out=timed_out, error=error, exit_code=code,
                            transcript_path=out_path, command=list(cmd),
                            tool_search_present=present, invalid=invalid)

    def check_variant(self, tr: Transcript) -> tuple[bool | None, str | None]:
        """(ToolSearch offered?, reason the run is invalid) from the ``init`` event."""
        if not tr.init_seen:
            return None, None
        present = TOOL_SEARCH in tr.tools_offered
        if present != self.tool_search:
            return present, (f"variant {self.variant()} but ToolSearch was "
                             f"{'offered' if present else 'not offered'} by the client")
        return present, None


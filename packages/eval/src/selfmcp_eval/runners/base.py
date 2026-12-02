"""Runner contract and the shared subprocess loop (timeout, transcript capture)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from selfmcp_eval.transcripts import Transcript


@dataclass(frozen=True)
class McpServer:
    name: str  # MCP server name as the client sees it ("self" for the hub)
    url: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class RunSpec:
    case_id: str
    arm: str
    prompt: str
    servers: list[McpServer]
    workdir: Path  # fresh empty dir per run; transcript is written here
    timeout_s: int = 300
    model: str | None = None
    max_budget_usd: float | None = None


@dataclass
class RunnerOutput:
    transcript: Transcript
    timed_out: bool = False
    error: str | None = None
    exit_code: int | None = None
    transcript_path: Path | None = None
    command: list[str] = field(default_factory=list)
    tool_search_present: bool | None = None  # from the client's init event, if any
    invalid: str | None = None  # the run did not test what its label says


class Runner(Protocol):
    name: str
    family: str  # client family as the hub sees it (claude-code, codex)
    default_mode: str  # full|compact

    def available(self) -> tuple[bool, str]: ...
    def variant(self) -> str: ...
    def isolation(self) -> str: ...
    async def run(self, spec: RunSpec) -> RunnerOutput: ...


def write_private(path: Path, text: str) -> None:
    """Write a file only the current user can read (it may hold a bearer token)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)  # pre-existing file: O_CREAT mode is not applied


def resolve_bin(name: str, override: str | None = None) -> str | None:
    """Find an executable (``claude.cmd`` etc. on Windows are found by ``which``)."""
    if override:
        return override if Path(override).exists() else shutil.which(override)
    return shutil.which(name)


async def run_process(cmd: list[str], *, cwd: Path, env: dict[str, str], timeout_s: float,
                      out_path: Path) -> tuple[list[str], bool, int | None, str]:
    """Run ``cmd``; stream stdout lines into ``out_path``. Returns (lines, timed_out,
    exit code, stderr tail)."""
    full_env = {**os.environ, **env}
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), env=full_env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024)
    lines: list[str] = []
    assert proc.stdout is not None and proc.stderr is not None

    async def pump() -> None:
        assert proc.stdout is not None
        with out_path.open("w", encoding="utf-8") as fh:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace")
                lines.append(line)
                fh.write(line)
                fh.flush()

    stderr_task = asyncio.create_task(proc.stderr.read())
    timed_out = False
    try:
        await asyncio.wait_for(pump(), timeout=timeout_s)
        await asyncio.wait_for(proc.wait(), timeout=10)
    except TimeoutError:
        timed_out = True
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=10)
    try:
        err = (await asyncio.wait_for(stderr_task, timeout=5)).decode("utf-8", "replace")
    except (TimeoutError, Exception):
        err = ""
    return lines, timed_out, proc.returncode, err[-2000:]

"""Codex runner: ``codex exec --json`` with a throwaway ``CODEX_HOME``.

The temp home gets a ``config.toml`` with only our MCP servers; the bearer token is passed
through an environment variable (``bearer_token_env_var``), never written to the file.
``tool_timeout_sec`` is NOT set: the long-job scenario must face Codex's real default
(60 s) to prove the async job pattern (PLAN A5).

Auth, in order:
- ``api-key``: ``CODEX_API_KEY`` / ``OPENAI_API_KEY`` is set: nothing is copied;
- ``login``: the user's ``auth.json`` is copied in; after the run, if Codex refreshed it
  (rotating the refresh token), the new file is written back atomically to the user's home
  so the old, now revoked, refresh token is not left behind. It is only written back when
  the user's file is still the one we copied (no concurrent refresh elsewhere).
When the ``codex`` binary is missing the runner reports itself unavailable and the harness
marks the client as skipped (it is not installed on every dev machine).
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
from pathlib import Path

from selfmcp_eval.runners.base import (
    RunnerOutput,
    RunSpec,
    resolve_bin,
    run_process,
    write_private,
)
from selfmcp_eval.transcripts import Transcript, parse_codex_jsonl

_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
API_KEY_VARS = ("CODEX_API_KEY", "OPENAI_API_KEY")


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class CodexRunner:
    name = "codex"
    family = "codex"
    default_mode = "compact"

    def __init__(self, *, bin_path: str | None = None, tool_timeout_s: int | None = None,
                 user_home: Path | None = None, extra_args: list[str] | None = None) -> None:
        self.bin = resolve_bin("codex", bin_path)
        self.tool_timeout_s = tool_timeout_s  # None: keep the client default (60 s)
        self.user_home = user_home or Path(os.environ.get("CODEX_HOME",
                                                          Path.home() / ".codex"))
        self.extra_args = list(extra_args or [])

    def available(self) -> tuple[bool, str]:
        if not self.bin:
            return False, "codex CLI not found on PATH"
        return True, self.bin

    def auth_mode(self) -> str:
        if any(os.environ.get(v) for v in API_KEY_VARS):
            return "api-key"
        if (self.user_home / "auth.json").is_file():
            return "login (auth.json copied, refreshed file written back)"
        return "none"

    def isolation(self) -> str:
        return f"temporary CODEX_HOME (only our MCP servers); auth: {self.auth_mode()}"

    def variant(self) -> str:
        return "default"

    def config_toml(self, spec: RunSpec) -> tuple[str, dict[str, str]]:
        """Return (config.toml text, env vars carrying bearer tokens)."""
        lines = ['approval_policy = "never"', 'sandbox_mode = "read-only"', ""]
        env: dict[str, str] = {}
        for i, s in enumerate(spec.servers):
            if not _TOML_KEY.match(s.name):
                raise ValueError(f"bad MCP server name {s.name!r}")
            lines.append(f"[mcp_servers.{s.name}]")
            lines.append(f"url = {_toml_str(s.url)}")
            if self.tool_timeout_s is not None:
                lines.append(f"tool_timeout_sec = {self.tool_timeout_s}")
            auth = s.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                var = f"SELFMCP_EVAL_TOKEN_{i}"
                env[var] = auth.split(" ", 1)[1]
                lines.append(f"bearer_token_env_var = {_toml_str(var)}")
            lines.append("")
        return "\n".join(lines), env

    def command(self, spec: RunSpec) -> list[str]:
        assert self.bin is not None
        cmd = [self.bin, "exec", "--json", "--skip-git-repo-check", "-C", str(spec.workdir)]
        if spec.model:
            cmd += ["-m", spec.model]
        return [*cmd, *self.extra_args, spec.prompt]

    async def run(self, spec: RunSpec) -> RunnerOutput:
        ok, why = self.available()
        if not ok:
            return RunnerOutput(Transcript(), error=f"skipped: {why}")
        spec.workdir.mkdir(parents=True, exist_ok=True)
        home = Path(tempfile.mkdtemp(prefix="selfmcp-eval-codex-"))
        try:
            text, env = self.config_toml(spec)
            write_private(home / "config.toml", text)
            original = self._copy_auth(home)
            env["CODEX_HOME"] = str(home)
            cmd = self.command(spec)
            out_path = spec.workdir / "transcript.jsonl"
            try:
                lines, timed_out, code, err = await run_process(
                    cmd, cwd=spec.workdir, env=env, timeout_s=spec.timeout_s,
                    out_path=out_path)
            finally:
                if original is not None:
                    self.write_back_auth(home, original)
        finally:
            shutil.rmtree(home, ignore_errors=True)
        tr = parse_codex_jsonl(lines)
        error = None
        if not lines and not timed_out:
            error = f"codex exited {code} without output: {err.strip()[:300]}"
        return RunnerOutput(tr, timed_out=timed_out, error=error, exit_code=code,
                            transcript_path=out_path, command=cmd)

    def _copy_auth(self, home: Path) -> bytes | None:
        """Copy the user's login into the temp home; returns the copied bytes."""
        if self.auth_mode() == "api-key":
            return None
        src = self.user_home / "auth.json"
        try:
            data = src.read_bytes()
        except OSError:
            return None
        write_private(home / "auth.json", data.decode("utf-8"))
        return data

    def write_back_auth(self, home: Path, original: bytes) -> bool:
        """Persist a refreshed ``auth.json`` (rotated refresh token) to the user's home."""
        try:
            new = (home / "auth.json").read_bytes()
        except OSError:
            return False
        dest = self.user_home / "auth.json"
        if new == original or not new.strip():
            return False
        try:
            if dest.read_bytes() != original:  # refreshed elsewhere meanwhile: keep theirs
                return False
        except OSError:
            return False
        tmp = dest.with_name(f".auth.json.selfmcp-eval-{os.getpid()}")
        try:
            write_private(tmp, new.decode("utf-8"))
            os.replace(tmp, dest)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink()
            return False
        return True

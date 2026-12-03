"""WS-Files test helpers: an app with the notes module + notes web, a real HTTP server and
plain ``git`` (the Obsidian Git plugin flow is ``git clone`` / ``commit`` / ``push`` over
smart HTTP with the token as Basic password)."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts import Principal
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import principal
from selfmcp_server.app import create_app
from selfmcp_server.mcp_front.testing import TokenMapVerifier, serve

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git CLI not installed")
# The hook is a /bin/sh script; Git for Windows runs it too, but that path is unverified
# until a Windows machine is available (B1/B7).
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX hook (B7)")

# Tokens are built at run time: never literals that look like credentials.
GIT_TOKEN = "-".join(["gt", "notes", "fixture"])
MCP_TOKEN = "-".join(["mt", "notes", "fixture"])
GUEST_TOKEN = "-".join(["gg", "notes", "fixture"])


def git_principal() -> Principal:
    return principal(scopes=frozenset({"git"}), label="obsidian")


def tokens() -> dict[str, Principal]:
    return {GIT_TOKEN: git_principal(), MCP_TOKEN: principal(),
            GUEST_TOKEN: principal(kind="guest", scopes=frozenset({"git"}))}


def git_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"), "GIT_TERMINAL_PROMPT": "0",
                "GIT_AUTHOR_NAME": "Obsidian", "GIT_AUTHOR_EMAIL": "obsidian@example.test",
                "GIT_COMMITTER_NAME": "Obsidian",
                "GIT_COMMITTER_EMAIL": "obsidian@example.test", "LC_ALL": "C"})
    return env


@dataclass
class Clone:
    dir: Path
    env: dict[str, str]

    async def git(self, *args: str, check: bool = True) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=self.dir, env=self.env, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        text = out.decode("utf-8", "replace")
        if check and proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {text}")
        return proc.returncode or 0, text

    def write(self, rel: str, content: str | bytes) -> None:
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")

    async def commit_all(self, message: str = "vault backup") -> None:
        await self.git("add", "-A")
        await self.git("commit", "-q", "-m", message)

    async def push(self, *args: str) -> tuple[int, str]:
        return await self.git("push", *args, check=False)


@dataclass
class GitStack:
    app: Any
    base: str  # http://127.0.0.1:<port>
    notes_root: Path
    tmp: Path

    def url(self, token: str | None = GIT_TOKEN, user: str = "obsidian") -> str:
        host = self.base.removeprefix("http://")
        cred = f"{user}:{token}@" if token else ""
        return f"http://{cred}{host}/git/notes.git"

    async def clone(self, name: str = "vault", token: str | None = GIT_TOKEN
                    ) -> tuple[int, str, Clone]:
        home = self.tmp / f"home-{name}"
        home.mkdir(exist_ok=True)
        c = Clone(self.tmp / name, git_env(home))
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", "-q", self.url(token), str(c.dir), env=c.env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        return proc.returncode or 0, out.decode("utf-8", "replace"), c

    @property
    def service(self) -> Any:
        from selfmcp_server.modules.notes_web import notes_service

        return notes_service(self.app.state.ctx)


@pytest.fixture
async def git_stack(settings: Settings, tmp_path: Path) -> AsyncIterator[GitStack]:
    app = create_app(settings, modules=["selfmcp_server.modules.notes",
                                        "selfmcp_server.modules.notes_web"],
                     services={"token_verifier": TokenMapVerifier(tokens())})
    async with serve(app) as url:
        stack = GitStack(app, url.removesuffix("/mcp"), settings.notes_dir, tmp_path)
        await stack.service.start()
        yield stack

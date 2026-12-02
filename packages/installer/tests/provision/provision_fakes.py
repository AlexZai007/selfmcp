"""Scripted stand-in for an SSH session: an in-memory file system plus regex rules."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path

from selfmcp_installer.ssh.client import CommandFailed, CommandResult

REPO = Path(__file__).resolve().parents[4]
BUNDLE = REPO / "deploy"
PEM = b"-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"

Rule = tuple[re.Pattern[str], Callable[[str], CommandResult] | CommandResult | str | int]


def res(cmd: str, code: int = 0, out: str = "", err: str = "") -> CommandResult:
    return CommandResult(command=cmd, exit_status=code, stdout=out, stderr=err)


class FakeRemote:
    def __init__(self, user: str = "selfmcp") -> None:
        self.user = user
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.uploads: list[tuple[Path, str]] = []
        self.rules: list[Rule] = []

    def on(self, pattern: str, reply: Callable[[str], CommandResult] | CommandResult | str | int,
           ) -> FakeRemote:
        """First matching rule wins; str = stdout with exit 0, int = exit status."""
        self.rules.insert(0, (re.compile(pattern), reply))
        return self

    async def run(self, command: str, *, check: bool = True, sudo: bool | None = None,
                  input: bytes | None = None, time_limit: float | None = 900) -> CommandResult:
        self.commands.append(command)
        result = res(command)
        for pattern, reply in self.rules:
            if pattern.search(command):
                if callable(reply):
                    result = reply(command)
                elif isinstance(reply, CommandResult):
                    result = reply
                elif isinstance(reply, str):
                    result = res(command, 0, reply)
                else:
                    result = res(command, reply)
                break
        if check and not result.ok:
            raise CommandFailed(result)
        return result

    async def sha256(self, path: str) -> str | None:
        data = self.files.get(path)
        return hashlib.sha256(data).hexdigest() if data is not None else None

    async def read_file(self, path: str) -> bytes | None:
        return self.files.get(path)

    async def write_file(self, path: str, data: bytes, *, mode: str = "0644",
                         owner: str = "root:root") -> bool:
        if self.files.get(path) == data:
            return False
        self.files[path] = data
        return True

    async def upload(self, local: Path, remote: str) -> None:
        self.uploads.append((local, remote))

    def ran(self, fragment: str) -> bool:
        return any(fragment in c for c in self.commands)

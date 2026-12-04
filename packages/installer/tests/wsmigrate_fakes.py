"""Fakes for the WS-Migrate/Trash/Device tests: hub, command runner, process probe, trash.

Token and secret values are built at runtime (gitleaks runs over history)."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from selfmcp_installer.clients import configs as C
from selfmcp_installer.clients.system import CommandResult
from selfmcp_installer.migrate.catalog import load_catalog
from selfmcp_installer.testing import fixtures_root

REPO = fixtures_root().parents[2]


def repo_catalog():
    return load_catalog(REPO / "catalog" / "connectors", REPO / "connectors",
                        local_only_dir=REPO / "catalog" / "local-only")


from selfmcp_installer.testing.hub import (  # noqa: E402,F401
    FAMILY,
    FakeHub,
    fake_token,
    owner_session,
)


@dataclass
class FakeProbe:
    running_clients: set[str] = field(default_factory=set)
    on_ask: Callable[[str], None] | None = None

    def running(self, client) -> bool:
        return client in self.running_clients


@dataclass
class FakeClaudeCli:
    """``claude mcp add/remove/add-json`` against ``~/.claude.json`` (user scope)."""

    config: Path
    calls: list[tuple[str, ...]] = field(default_factory=list)
    log: list[str] | None = None

    def _cf(self) -> C.ConfigFile:
        return C.ConfigFile("claude_code", self.config, "json", "claude_code_config", "user")

    def __call__(self, argv: tuple[str, ...]) -> CommandResult | None:
        if not argv or not argv[0].endswith("claude"):
            return None
        self.calls.append(argv)
        sub = argv[1:3]
        if self.log is not None:
            name = {"add": "self", "add-json": argv[-2]}.get(argv[2], argv[-1])
            self.log.append(f"mcp {argv[2]} {name}")
        if sub == ("mcp", "add"):
            url = argv[argv.index("self") + 1]
            headers = {}
            if "--header" in argv:
                k, _, v = argv[argv.index("--header") + 1].partition(": ")
                headers[k] = v
            C.edit(self._cf(), lambda d: C.add_self_json(d, url, headers))
        elif sub == ("mcp", "remove"):
            name = argv[-1]
            cf = self._cf()
            if name == C.SELF:
                C.edit(cf, lambda d: C.remove_self(d, cf))
            else:
                C.edit(cf, lambda d: C.remove_entries(d, cf, (name,)))
        elif sub == ("mcp", "add-json"):
            name, body = argv[-2], json.loads(argv[-1])
            C.edit(self._cf(), lambda d: d.setdefault("mcpServers", {}).setdefault(name, body))
        return CommandResult(0)


@dataclass
class RecordingRunner:
    programs: dict[str, str] = field(default_factory=dict)
    results: dict[tuple[str, ...], CommandResult] = field(default_factory=dict)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    hooks: list[Callable[[tuple[str, ...]], CommandResult | None]] = field(
        default_factory=list)

    def which(self, program: str) -> str | None:
        return self.programs.get(program)

    def run(self, argv: Sequence[str], *, timeout: float = 120.0) -> CommandResult:
        key = tuple(argv)
        self.calls.append(key)
        for h in self.hooks:
            res = h(key)
            if res is not None:
                return res
        for n in range(len(key), 0, -1):
            if key[:n] in self.results:
                return self.results[key[:n]]
        return CommandResult(0)


@dataclass
class FolderTrash:
    """A stand-in OS Trash: moves the file into a folder (os.replace), keeps the order."""

    folder: Path
    sent: list[str] = field(default_factory=list)
    refuse: set[str] = field(default_factory=set)

    def send(self, path: str) -> None:
        self.sent.append(path)
        if path in self.refuse:
            raise PermissionError("refused")
        self.folder.mkdir(parents=True, exist_ok=True)
        os.replace(path, self.folder / f"{len(self.sent)}-{Path(path).name}")


def all_strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, Mapping):
        return [s for v in obj.values() for s in all_strings(v)]
    if isinstance(obj, list | tuple):
        return [s for v in obj for s in all_strings(v)]
    return []

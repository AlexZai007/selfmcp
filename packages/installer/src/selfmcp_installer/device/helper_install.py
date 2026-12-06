"""Install the optional device helper and its Claude Code ``SessionStart`` hook (ARCH §5.5,
§13.3 row 10; ADR 0020 #30).

The helper token is issued here and nowhere else in the installer: ``HubApi.issue_token``
with the wizard's ``OwnerSession`` and purpose ``helper``; ``check_binding`` refuses it
unless its scope set is exactly ``{device:facts}`` and it is bound to the registered
device. The token is written owner-only next to the helper and never stored in the state.

The hook runs the copied ``helper.py`` with the absolute ``uv`` path (``uv run
--no-project --python 3.12``), so it needs neither the installer's temporary environment
nor a system Python. Forward slashes are used on Windows too: Claude Code runs hooks in
Git Bash there. Codex has no equivalent hook yet (blocked on B3), so only Claude Code gets
one. Uninstall removes only our hook entry from ``settings.json``; files stay.
"""

from __future__ import annotations

import importlib.util
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from selfmcp_installer.clients.configs import ConfigFile, edit
from selfmcp_installer.clients.system import (
    CommandRunner,
    atomic_write,
    private_dir,
    write_private_file,
)
from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.device.hub import HubApi, OwnerSession, check_binding

HELPER_DIR = ("device-helper",)
CONFIG_SCHEMA = "selfmcp.device-helper/v1"
HOOK_EVENT = "SessionStart"
HOOK_MATCHER = "startup"
HOOK_TIMEOUT_S = 10
MARKER = "selfmcp-device-helper"


class HelperError(RuntimeError):
    pass


def helper_source() -> Path:
    """``helper.py`` of the installed ``selfmcp-device-helper`` package."""
    spec = importlib.util.find_spec("selfmcp_device_helper")
    if spec is None or not spec.submodule_search_locations:
        raise HelperError("the device helper package is not installed")
    return Path(next(iter(spec.submodule_search_locations))) / "helper.py"


def hook_command(uv_path: Path, script: Path, os_name: OsName) -> str:
    # Forward slashes for every target: Claude Code runs hooks in Git Bash on Windows, and a
    # macOS path is POSIX, so the command never depends on the OS the installer runs on.
    del os_name  # kept in the signature: the command is built for a named target OS
    return (f'"{uv_path.as_posix()}" run --no-project --quiet --python 3.12 '
            f'"{script.as_posix()}" report  # {MARKER}')


def _ours(hook: Any) -> bool:
    return isinstance(hook, dict) and MARKER in str(hook.get("command", ""))


def _set_hook(data: Any, command: str | None) -> None:
    hooks = data.setdefault("hooks", {})
    groups = hooks.get(HOOK_EVENT) or []
    kept: list[Any] = []
    for g in groups:
        if not isinstance(g, dict):
            kept.append(g)
            continue
        inner = [h for h in g.get("hooks") or [] if not _ours(h)]
        if inner:
            kept.append({**g, "hooks": inner})
        elif not any(_ours(h) for h in g.get("hooks") or []):
            kept.append(g)
    if command is not None:
        kept.append({"matcher": HOOK_MATCHER, "hooks": [
            {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}]})
    if kept:
        hooks[HOOK_EVENT] = kept
    else:
        hooks.pop(HOOK_EVENT, None)
        if not hooks:
            data.pop("hooks", None)


def _settings(home: Path) -> ConfigFile:
    path = home / ".claude" / "settings.json"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, "{}\n")
    return ConfigFile("claude_code", path, "json", "claude_settings", "user")


def hook_installed(home: Path) -> bool:
    path = home / ".claude" / "settings.json"
    if not path.is_file():
        return False
    data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    groups = (data.get("hooks") or {}).get(HOOK_EVENT) or []
    return any(_ours(h) for g in groups if isinstance(g, dict) for h in g.get("hooks") or [])


@dataclass(frozen=True)
class HelperInstall:
    folder: Path
    script: Path
    command: str
    connection_id: UUID


async def install_helper(*, hub: HubApi, owner: OwnerSession, device_id: UUID, home: Path,
                         selfmcp_dir: Path, os_name: OsName, server_url: str,
                         local_mcps: Sequence[str], uv_path: Path, runner: CommandRunner,
                         source: Path | None = None) -> HelperInstall:
    tok = check_binding(await hub.issue_token(owner, device_id=device_id, purpose="helper"),
                        device_id, "helper")
    folder = private_dir(selfmcp_dir.joinpath(*HELPER_DIR), os_name, runner)
    script = folder / "helper.py"
    write_private_file(script, (source or helper_source()).read_text(encoding="utf-8"),
                       os_name, runner)
    config = {"schema": CONFIG_SCHEMA, "url": server_url.rstrip("/").removesuffix("/mcp"),
              "device_id": str(device_id), "os": os_name, "local_mcps": list(local_mcps)}
    write_private_file(folder / "config.json", json.dumps(config, indent=2) + "\n",
                       os_name, runner)
    write_private_file(folder / "token", tok.token.get_secret_value() + "\n", os_name, runner)
    command = hook_command(uv_path, script, os_name)
    edit(_settings(home), lambda d: _set_hook(d, command))
    return HelperInstall(folder, script, command, tok.connection_id)


def uninstall_hook(home: Path) -> bool:
    """Remove our ``SessionStart`` entry; other hooks and settings stay as they are."""
    path = home / ".claude" / "settings.json"
    if not path.is_file():
        return False
    return edit(ConfigFile("claude_code", path, "json", "claude_settings", "user"),
                lambda d: _set_hook(d, None))

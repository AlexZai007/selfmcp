"""Client MCP configs: find them, read their entries, edit them (ARCH §13.5, §13.8).

One reader for the four clients, so the scanner (WS-Scan), the migration and the rewrite
see the same entries:

- Claude Code ``~/.claude.json``: ``mcpServers`` (scope ``user``) and
  ``projects.<dir>.mcpServers`` (scope ``project``);
- Claude Desktop ``claude_desktop_config.json`` (Windows: also the MSIX copy), Cursor
  ``~/.cursor/mcp.json``: ``mcpServers``;
- Codex ``$CODEX_HOME/config.toml``: ``[mcp_servers.<name>]``;
- OpenCode ``~/.config/opencode/opencode.json``: ``mcp`` (ADR 0103).

Project ``.mcp.json`` files are never read here: they are report-only (O22, WS-Scan).
Edits go through ``edit_json`` / ``edit_toml``: parse, change, write atomically, and refuse
when the file changed between read and write.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import tomlkit

from selfmcp_installer.clients.system import atomic_write
from selfmcp_installer.contracts.findings import Finding
from selfmcp_installer.contracts.types import ClientId, OsName
from selfmcp_installer.paths.tables import resolve

ConfigFormat = Literal["json", "toml"]
Scope = Literal["user", "project", "desktop", "cursor", "codex", "opencode"]
SELF = "self"

# Path-table source -> (client, format, scope of its top-level entries)
_SOURCES: dict[str, tuple[ClientId, ConfigFormat, Scope]] = {
    "claude_code_config": ("claude_code", "json", "user"),
    "claude_desktop_config": ("claude_desktop", "json", "desktop"),
    "claude_desktop_msix": ("claude_desktop", "json", "desktop"),
    "cursor_config": ("cursor", "json", "cursor"),
    "codex_config": ("codex", "toml", "codex"),
    "opencode_config": ("opencode", "json", "opencode"),
}


def servers_key(cf: ConfigFile) -> str:
    """Where a client keeps its MCP entries: Codex ``mcp_servers``, OpenCode ``mcp``
    (``{"type": "local", "command": [...], "environment": {...}}`` or ``{"type":
    "remote", "url": ..., "headers": {...}}``), the others ``mcpServers``."""
    if cf.fmt == "toml":
        return "mcp_servers"
    return "mcp" if cf.client == "opencode" else "mcpServers"


class ConfigError(ValueError):
    """A config file cannot be parsed or changed safely; ``str(e)`` is plain text."""


@dataclass(frozen=True)
class ConfigFile:
    client: ClientId
    path: Path
    fmt: ConfigFormat
    source: str  # path-table id, e.g. ``claude_desktop_msix``
    scope: Scope


@dataclass(frozen=True)
class Entry:
    config: ConfigFile
    scope: Scope
    name: str
    body: Mapping[str, Any]
    project: str | None = None  # Claude Code project folder (scope ``project``)

    @property
    def client(self) -> ClientId:
        return self.config.client

    @property
    def key(self) -> str:
        """``client/name`` for user-level entries, ``client/project:<dir>/name`` else."""
        if self.project is not None:
            return f"{self.client}/project:{self.project}/{self.name}"
        return f"{self.client}/{self.name}"

    def finding(self, os_name: OsName) -> Finding:
        payload: dict[str, Any] = {"client": self.client, "name": self.name,
                                   "scope": self.scope, "entry": dict(self.body),
                                   "config_source": self.config.source}
        if self.project is not None:
            payload["project"] = self.project
        return Finding("mcp_entry", self.config.path, os_name, payload,
                       "may_contain_secrets")


def config_files(os_name: OsName, env: Mapping[str, str]) -> list[ConfigFile]:
    out: list[ConfigFile] = []
    for r in resolve(os_name, env):
        meta = _SOURCES.get(r.spec.source)
        if meta is None:
            continue
        for p in r.matches():
            if p.is_file():
                out.append(ConfigFile(meta[0], p, meta[1], r.spec.source, meta[2]))
    return out


def fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(cf: ConfigFile) -> Any:
    text = cf.path.read_text(encoding="utf-8-sig")
    try:
        if cf.fmt == "json":
            return json.loads(text) if text.strip() else {}
        return tomlkit.parse(text)
    except ValueError as e:  # json.JSONDecodeError and tomlkit errors are ValueErrors
        raise ConfigError(f"{cf.path.name} could not be read ({type(e).__name__}); "
                          "fix or close the client and rescan") from None


def _servers(data: Any, key: str) -> Mapping[str, Any]:
    v = data.get(key) if isinstance(data, Mapping) else None
    return v if isinstance(v, Mapping) else {}


def read_entries(cf: ConfigFile) -> list[Entry]:
    data = load(cf)
    out: list[Entry] = []
    key = servers_key(cf)
    for name, body in _servers(data, key).items():
        if isinstance(body, Mapping):
            out.append(Entry(cf, cf.scope, str(name), _plain(body)))
    if cf.client == "claude_code":
        for proj, pdata in _servers(data, "projects").items():
            if not isinstance(pdata, Mapping):
                continue
            for name, body in _servers(pdata, "mcpServers").items():
                if isinstance(body, Mapping):
                    out.append(Entry(cf, "project", str(name), _plain(body),
                                     project=str(proj)))
    return out


def _plain(value: Any) -> Any:
    """tomlkit items -> plain JSON-able Python values."""
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if hasattr(value, "unwrap"):
        return value.unwrap()
    return value


def all_entries(os_name: OsName, env: Mapping[str, str]) -> Iterator[Entry]:
    for cf in config_files(os_name, env):
        yield from read_entries(cf)


def entry_findings(os_name: OsName, env: Mapping[str, str]) -> list[Finding]:
    """``mcp_entry`` findings for every client entry (what WS-Scan reports)."""
    return [e.finding(os_name) for e in all_entries(os_name, env)]


# ------------------------------------------------------------------ edits

def _dump_json(data: Any, original: str) -> str:
    indent = 2
    for line in original.splitlines()[1:3]:
        stripped = len(line) - len(line.lstrip(" "))
        if stripped:
            indent = stripped
            break
    text = json.dumps(data, indent=indent, ensure_ascii=False)
    return text + ("\n" if original.endswith("\n") or not original else "")


def edit(cf: ConfigFile, change: Callable[[Any], None], *,
         expect_fingerprint: str | None = None) -> bool:
    """Apply ``change`` to the parsed file in place and write it back atomically.

    Returns whether anything changed. ``expect_fingerprint`` (from ``fingerprint``) refuses
    the write when the file changed since it was read (a running client wrote to it)."""
    if expect_fingerprint is not None and fingerprint(cf.path) != expect_fingerprint:
        raise ConfigError(f"{cf.path.name} changed while the installer was working; "
                          "close the client and retry")
    raw = cf.path.read_bytes()
    before = raw.decode("utf-8-sig")
    data = load(cf)
    change(data)
    after = _dump_json(data, before) if cf.fmt == "json" else tomlkit.dumps(data)
    if after == before:
        return False
    if cf.path.read_bytes() != raw:
        raise ConfigError(f"{cf.path.name} changed during the edit; retry")
    atomic_write(cf.path, after)
    return True


def remove_entries(data: Any, cf: ConfigFile, names: tuple[str, ...]) -> None:
    key = servers_key(cf)
    servers = data.get(key) if isinstance(data, Mapping) else None
    if servers is None:
        return
    for n in names:
        if n in servers and n != SELF:
            del servers[n]


def remove_self(data: Any, cf: ConfigFile) -> None:
    """Rollback only: drop the ``self`` entry the installer added."""
    key = servers_key(cf)
    servers = data.get(key) if isinstance(data, Mapping) else None
    if servers is not None and SELF in servers:
        del servers[SELF]


def add_self_json(data: Any, url: str, headers: Mapping[str, str] | None = None) -> None:
    servers = data.setdefault("mcpServers", {})
    body: dict[str, Any] = {"url": url}
    if headers:
        body["headers"] = dict(headers)
    servers[SELF] = body


def add_self_toml(data: Any, url: str, *, headers: Mapping[str, str] | None = None) -> None:
    servers = data.get("mcp_servers")
    if servers is None:
        servers = tomlkit.table(is_super_table=True)
        data["mcp_servers"] = servers
    t = tomlkit.table()
    t["url"] = url
    t["tool_timeout_sec"] = 300
    if headers:
        h = tomlkit.inline_table()
        h.update(dict(headers))
        t["http_headers"] = h
    servers[SELF] = t


def add_self_opencode(data: Any, url: str,
                      headers: Mapping[str, str] | None = None) -> None:
    servers = data.setdefault("mcp", {})
    body: dict[str, Any] = {"type": "remote", "url": url, "enabled": True}
    if headers:
        body["headers"] = dict(headers)
    servers[SELF] = body


def stale_project_selfs(cf: ConfigFile, url: str) -> list[str]:
    """Claude Code project folders whose own ``self`` (``projects.<dir>.mcpServers.self``,
    "local" scope in Claude Code) points anywhere but ``url``. Such an entry wins over the
    user-level one in that folder, so Claude Code would keep calling an old server."""
    if cf.client != "claude_code" or cf.fmt != "json":
        return []
    out: list[str] = []
    for proj, pdata in _servers(load(cf), "projects").items():
        if not isinstance(pdata, Mapping):
            continue
        body = _servers(pdata, "mcpServers").get(SELF)
        if isinstance(body, Mapping) and str(body.get("url")) != url:
            out.append(str(proj))
    return out


def drop_project_selfs(data: Any, projects: tuple[str, ...]) -> None:
    """Remove ``self`` from those Claude Code project folders (the backup holds a full
    copy of the file first; ``rollback-clients`` / the ``.orig`` copy bring it back)."""
    projs = data.get("projects") if isinstance(data, Mapping) else None
    if not isinstance(projs, dict):
        return
    for p in projects:
        servers = projs.get(p, {}).get("mcpServers") if isinstance(projs.get(p), dict) \
            else None
        if isinstance(servers, dict):
            servers.pop(SELF, None)


def self_mentions(cf: ConfigFile, url: str) -> bool | None:
    """None without a user-level ``self``; else whether its entry mentions ``url``
    anywhere (a URL field, or an argument of a local bridge command)."""
    body = _servers(load(cf), servers_key(cf)).get(SELF)
    if not isinstance(body, Mapping):
        return None
    return url in json.dumps(_plain(body))


def has_self(cf: ConfigFile, url: str | None = None) -> bool:
    key = servers_key(cf)
    body = _servers(load(cf), key).get(SELF)
    if not isinstance(body, Mapping):
        return False
    return url is None or str(body.get("url")) == url

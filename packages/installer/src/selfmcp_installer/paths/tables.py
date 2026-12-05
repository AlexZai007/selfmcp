"""Where each source lives on macOS and Windows (ARCH §13.5, §13.9). Data only.

The resolver takes an **env map** (``HOME``, ``USERPROFILE``, ``APPDATA``,
``LOCALAPPDATA``, ``CODEX_HOME``, ``OneDrive``), never ``os.environ`` directly, so the
macOS and Windows tables both run on any host against ``tests/fixtures/home``. Patterns
are POSIX-style globs relative to their base (``*`` within one folder, ``**`` across
folders); the scanner (WS-Scan) walks them. ``verify=True`` marks paths ARCH still lists
as *(verify)* — confirm them on a real machine (B7) before relying on them.

Project ``.mcp.json`` files are not in the tables: their folders come from
``~/.claude.json`` ``projects.<path>`` keys, and they are report-only (O22).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from selfmcp_installer.contracts.findings import FindingKind
from selfmcp_installer.contracts.types import ClientId, OsName

EnvVar = Literal["HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME", "OneDrive"]
SyncKind = Literal["icloud", "onedrive"]


class PathsError(ValueError):
    pass


@dataclass(frozen=True)
class PathSpec:
    source: str  # stable id, used in logs and expected.yaml
    base: EnvVar
    pattern: str
    kind: FindingKind
    client: ClientId | None = None
    verify: bool = False


@dataclass(frozen=True)
class SyncRoot:
    kind: SyncKind
    base: EnvVar
    pattern: str
    verify: bool = False


def _claude(base: EnvVar) -> tuple[PathSpec, ...]:
    return (
        PathSpec("claude_md", base, ".claude/CLAUDE.md", "claude_md"),
        PathSpec("claude_skills", base, ".claude/skills/*", "claude_skill"),
        PathSpec("claude_agents", base, ".claude/agents/**/*.md", "claude_agent"),
        PathSpec("claude_commands", base, ".claude/commands/**/*.md", "claude_command"),
        PathSpec("claude_memory", base, ".claude/projects/*/memory/**/*.md", "claude_memory"),
        PathSpec("claude_code_config", base, ".claude.json", "mcp_entry", "claude_code"),
        PathSpec("claude_settings", base, ".claude/settings.json", "client_env",
                 "claude_code"),
        PathSpec("cursor_config", base, ".cursor/mcp.json", "mcp_entry", "cursor"),
        # OpenCode keeps its global config in ~/.config/opencode on every OS (ADR 0103)
        PathSpec("opencode_config", base, ".config/opencode/opencode.json", "mcp_entry",
                 "opencode"),
    )


_CODEX: tuple[PathSpec, ...] = (
    PathSpec("codex_config", "CODEX_HOME", "config.toml", "mcp_entry", "codex"),
    PathSpec("codex_agents_md", "CODEX_HOME", "AGENTS.md", "codex_agents_md", "codex"),
    PathSpec("codex_skills", "CODEX_HOME", "skills/*", "claude_skill", "codex"),
)

MACOS: tuple[PathSpec, ...] = (
    # Obsidian registry first; a folder walk only on "find more vaults".
    PathSpec("obsidian_registry", "HOME",
             "Library/Application Support/obsidian/obsidian.json", "obsidian_registry"),
    PathSpec("obsidian_icloud", "HOME",
             "Library/Mobile Documents/iCloud~md~obsidian/Documents/*", "obsidian_vault"),
    *_claude("HOME"),
    PathSpec("claude_desktop_config", "HOME",
             "Library/Application Support/Claude/claude_desktop_config.json", "mcp_entry",
             "claude_desktop"),
    *_CODEX,
)

WINDOWS: tuple[PathSpec, ...] = (
    PathSpec("obsidian_registry", "APPDATA", "obsidian/obsidian.json", "obsidian_registry"),
    PathSpec("obsidian_icloud", "USERPROFILE", "iCloudDrive/iCloud~md~obsidian/*",
             "obsidian_vault", verify=True),
    *_claude("USERPROFILE"),
    PathSpec("claude_desktop_config", "APPDATA", "Claude/claude_desktop_config.json",
             "mcp_entry", "claude_desktop"),
    PathSpec("claude_desktop_msix", "LOCALAPPDATA",
             "Packages/Claude_*/LocalCache/Roaming/Claude/claude_desktop_config.json",
             "mcp_entry", "claude_desktop", verify=True),
    *_CODEX,
)


def _excludes(home: EnvVar) -> tuple[PathSpec, ...]:
    return (
        PathSpec("claude_transcripts", home, ".claude/projects/**/*.jsonl", "excluded"),
        PathSpec("codex_sessions", "CODEX_HOME", "sessions/**", "excluded"),
        PathSpec("codex_archived_sessions", "CODEX_HOME", "archived_sessions/**", "excluded"),
        PathSpec("codex_history", "CODEX_HOME", "history.jsonl", "excluded"),
        # may hold the SSH password from the chat (O6)
        PathSpec("selfmcp_dir", home, ".selfmcp/**", "excluded"),
    )


# Never read, never uploaded, never trashed.
HARD_EXCLUDES: Mapping[OsName, tuple[PathSpec, ...]] = {
    "macos": _excludes("HOME"), "windows": _excludes("USERPROFILE")}

SYNC_ROOTS: Mapping[OsName, tuple[SyncRoot, ...]] = {
    "macos": (SyncRoot("icloud", "HOME", "Library/Mobile Documents"),
              SyncRoot("onedrive", "HOME", "Library/CloudStorage/OneDrive*")),
    # OneDrive Known Folder Move puts Documents/Desktop under %OneDrive% (§13.9).
    "windows": (SyncRoot("onedrive", "OneDrive", ""),
                SyncRoot("icloud", "USERPROFILE", "iCloudDrive", verify=True)),
}

TABLES: Mapping[OsName, tuple[PathSpec, ...]] = {"macos": MACOS, "windows": WINDOWS}
HOME_VAR: Mapping[OsName, EnvVar] = {"macos": "HOME", "windows": "USERPROFILE"}


# ------------------------------------------------------------------ resolver

def bases(os_name: OsName, env: Mapping[str, str]) -> dict[EnvVar, Path]:
    """The base folders for ``os_name`` from ``env``, with the documented defaults
    (``CODEX_HOME`` → ``<home>/.codex``; Windows ``APPDATA``/``LOCALAPPDATA`` →
    ``<home>/AppData/{Roaming,Local}``). ``OneDrive`` is absent when not set."""
    home_var = HOME_VAR[os_name]
    home = env.get(home_var)
    if not home:
        raise PathsError(f"{home_var} is not set")
    h = Path(home)
    out: dict[EnvVar, Path] = {home_var: h,
                               "CODEX_HOME": Path(env.get("CODEX_HOME") or h / ".codex")}
    if os_name == "windows":
        out["APPDATA"] = Path(env.get("APPDATA") or h / "AppData" / "Roaming")
        out["LOCALAPPDATA"] = Path(env.get("LOCALAPPDATA") or h / "AppData" / "Local")
        if env.get("OneDrive"):
            out["OneDrive"] = Path(env["OneDrive"])
    return out


@dataclass(frozen=True)
class Resolved:
    spec: PathSpec
    base: Path

    def matches(self) -> list[Path]:
        """Existing paths for this spec, sorted. Literal patterns: the file if it exists."""
        if not self.base.is_dir():
            return []
        if not any(c in self.spec.pattern for c in "*?["):
            p = self.base.joinpath(*self.spec.pattern.split("/"))
            return [p] if p.exists() else []
        return sorted(self.base.glob(self.spec.pattern))


def resolve(os_name: OsName, env: Mapping[str, str]) -> tuple[Resolved, ...]:
    b = bases(os_name, env)
    return tuple(Resolved(s, b[s.base]) for s in TABLES[os_name] if s.base in b)


_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def _glob_re(pattern: str) -> re.Pattern[str]:
    rx = _GLOB_CACHE.get(pattern)
    if rx is None:
        parts = []
        for tok in re.split(r"(\*\*/?|\*|\?)", pattern):
            if tok in ("**", "**/"):
                parts.append(".*")
            elif tok == "*":
                parts.append("[^/]*")
            elif tok == "?":
                parts.append("[^/]")
            else:
                parts.append(re.escape(tok))
        rx = _GLOB_CACHE[pattern] = re.compile("".join(parts) + r"\Z", re.IGNORECASE)
    return rx


def _rel(path: Path, base: Path) -> str | None:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return None


def excluded_by(path: Path, os_name: OsName, env: Mapping[str, str]) -> PathSpec | None:
    """The hard exclude that covers ``path`` (or a parent of it), if any. Matching is
    case-insensitive on both systems (macOS volumes usually are)."""
    b = bases(os_name, env)
    for spec in HARD_EXCLUDES[os_name]:
        base = b.get(spec.base)
        rel = None if base is None else _rel(path, base)
        if rel is None:
            continue
        rx = _glob_re(spec.pattern)
        if rx.match(rel) or (spec.pattern.endswith("/**")
                             and rx.match(rel + "/")):
            return spec
    return None


def sync_root_of(path: Path, os_name: OsName, env: Mapping[str, str]) -> SyncKind | None:
    """iCloud/OneDrive root that holds ``path`` (Trash there syncs to other devices)."""
    b = bases(os_name, env)
    for root in SYNC_ROOTS[os_name]:
        base = b.get(root.base)
        rel = None if base is None else _rel(path, base)
        if rel is None:
            continue
        if not root.pattern or rel == "." or _glob_re(root.pattern + "/**").match(rel) \
                or _glob_re(root.pattern).match(rel):
            return root.kind
    return None


def fixture_env(os_name: OsName, home: Path, *, onedrive: Path | None = None) -> dict[str, str]:
    """The env map a test passes for a materialized fixture home."""
    if os_name == "macos":
        return {"HOME": str(home)}
    env = {"USERPROFILE": str(home), "APPDATA": str(home / "AppData" / "Roaming"),
           "LOCALAPPDATA": str(home / "AppData" / "Local")}
    if onedrive is not None:
        env["OneDrive"] = str(onedrive)
    return env

"""Content roots (ARCH §13.7): the known folders whose files may be uploaded and, once
confirmed, offered for the OS Trash.

``content_root(path, ...)`` names the group of a content file and the folder it belongs
to (a vault root, ``~/.claude/skills``, ``~/.claude/projects``, ...). The name
alone is not enough: a link (a symlinked skill folder, a junction) can make a path that
reads ``~/.claude/skills/x/SKILL.md`` open a file anywhere on the disk. ``contained``
resolves every link and requires the real file to sit under the real content root, never
in a hard exclude, never in ``~/.claude/projects`` outside a ``memory`` folder. The
scanner uses it to mark such content **upload-only**; the cleanup groups and the mover
use it so nothing outside the roots ever reaches the Trash.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.paths.host import os_open_path
from selfmcp_installer.paths.tables import HOME_VAR, bases, excluded_by

_SLUG = re.compile(r"[^a-z0-9_.-]+")
# client and project configs: never offered, whether named so or reached through a link
NEVER_NAMES = frozenset({".mcp.json", ".claude.json", "claude_desktop_config.json",
                         "config.toml", "mcp.json", "settings.json", "obsidian.json",
                         "opencode.json"})
_CLAUDE_DIRS = (("skills", "claude-skills", "Claude Code skills"),
                ("agents", "claude-agents", "Claude Code agents"),
                ("commands", "claude-commands", "Claude Code commands"))
OUTSIDE = "a link to a file outside its content folder"
# env vars that name folders (resolved before a hard-exclude check of a real path)
_FOLDER_VARS = frozenset({"HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME",
                          "OneDrive"})


def _slug(text: str) -> str:
    return _SLUG.sub("-", text.lower()).strip("-.")[:40] or "vault"


def real_path(path: Path, os_name: OsName) -> Path:
    """``path`` with every link and junction resolved (what an open or a move hits)."""
    real = os.path.realpath(os_open_path(path, os_name))
    if real.startswith("\\\\?\\UNC\\"):
        real = "\\\\" + real[8:]
    elif real.startswith("\\\\?\\"):
        real = real[4:]
    return Path(real)


def _key(p: Path, fold: bool) -> str:
    s = str(p).rstrip("/\\")
    return s.lower() if fold else s


def under(path: Path, root: Path, *, fold: bool = True) -> bool:
    """``path`` is ``root`` or inside it (either separator; case-insensitive when
    ``fold``). A root that names no folder ("", "/", "C:\\") contains nothing."""
    k, r = _key(path, fold), _key(root, fold)
    if not r or re.fullmatch(r"[A-Za-z]:", r):
        return False
    return k == r or k.startswith(r + "/") or k.startswith(r + "\\")


def _folds(real: Path) -> bool:
    """The volume holding ``real`` ignores case (macOS and NTFS default). A
    case-sensitive volume, or a root that cannot be checked, compares exactly."""
    s = str(real)
    alt = s.swapcase()
    if alt == s:
        return False
    try:
        return os.path.samefile(s, alt)
    except OSError:
        return False


def _real_env(env: Mapping[str, str]) -> dict[str, str]:
    return {k: (os.path.realpath(v) if k in _FOLDER_VARS and v else v)
            for k, v in env.items()}


def content_root(path: Path, os_name: OsName, env: Mapping[str, str],
                 vaults: Mapping[str, Path]) -> tuple[str, str, Path] | None:
    """``(group id, title, content root)`` for ``path`` as written, ``None`` if it is not
    content (or never offered). Links are not followed here; see ``contained``."""
    for name, root in vaults.items():
        if path.is_relative_to(root):
            if ".obsidian" in path.relative_to(root).parts:
                return None
            return f"obsidian-{_slug(name)}", f"Obsidian vault {name}", root
    b = bases(os_name, env)
    claude = b[HOME_VAR[os_name]] / ".claude"
    codex = b["CODEX_HOME"]
    if path == claude / "CLAUDE.md":  # a single file: its root is the file itself
        return "claude-md", "Claude Code CLAUDE.md", path
    for sub, gid, title in _CLAUDE_DIRS:
        if path.is_relative_to(claude / sub):
            return gid, title, claude / sub
    projects = claude / "projects"
    if path.is_relative_to(projects):
        rel = path.relative_to(projects).parts
        if len(rel) >= 3 and rel[1] == "memory":
            # root = projects/: a memory folder linked out is like a skill folder linked
            # out; ``outside_reason`` still requires a ``memory`` folder in the real path
            return "claude-memory", "Claude Code memory", projects
        return None
    if path == codex / "AGENTS.md":
        return "codex-agents-md", "Codex AGENTS.md", path
    if path.is_relative_to(codex / "skills"):
        return "codex-skills", "Codex skills", codex / "skills"
    return None


def outside_reason(path: Path, root: Path, os_name: OsName,
                   env: Mapping[str, str]) -> str | None:
    """Why the real file behind ``path`` is not safely inside ``root`` (``None`` = it is).

    Both sides are resolved: a single-file root (CLAUDE.md, AGENTS.md) must resolve to
    the very file named so, a vault or ``~/.claude/skills`` that is itself a link (a
    dotfiles checkout) still counts, a single skill folder linked to elsewhere does not.
    """
    real = real_path(path, os_name)
    # a single-file root (CLAUDE.md, AGENTS.md) is the file as named in its real folder,
    # not whatever it links to; a folder root is followed (a dotfiles ~/.claude/skills)
    real_root = (real_path(root.parent, os_name) / root.name if path == root
                 else real_path(root, os_name))
    # what the real file *is* comes first: such a target is not even uploaded
    if real.name.lower() in NEVER_NAMES:
        return "a link to a client or project config file"
    if excluded_by(real, os_name, env) is not None or \
            excluded_by(real, os_name, _real_env(env)) is not None:
        return "a link to an excluded file"
    if not under(real, real_root, fold=_folds(real_root)):
        return OUTSIDE
    if any(part.lower() == ".obsidian"
           for part in Path(str(real)[len(str(real_root).rstrip("/\\")):]).parts):
        return "a link into Obsidian's own settings"
    home = bases(os_name, env)[HOME_VAR[os_name]]
    projects = real_path(home / ".claude" / "projects", os_name)
    if under(real, projects):
        rel = Path(str(real)[len(str(projects).rstrip("/\\")) + 1:]).parts
        if not (len(rel) >= 3 and rel[1].lower() == "memory"):
            return "inside ~/.claude/projects but not in a memory folder"
    return None


def contained(path: Path, os_name: OsName, env: Mapping[str, str],
              vaults: Mapping[str, Path]) -> tuple[str, str, Path] | None:
    """``content_root`` that also holds for the real file behind every link."""
    g = content_root(path, os_name, env, vaults)
    if g is None or outside_reason(path, g[2], os_name, env) is not None:
        return None
    return g

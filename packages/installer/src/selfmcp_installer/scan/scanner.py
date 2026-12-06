"""Scanners (ARCH §13.5): Obsidian vaults, Claude Code content, MCP client configs.

``scan(os, env)`` walks the path tables for one OS against an env map and returns every
``Finding``. Rules it keeps:

- hard excludes (transcripts ``.jsonl``, Codex sessions/history, ``~/.selfmcp``) are
  reported as ``excluded`` and never opened, wherever they turn up;
- a project ``.mcp.json`` is read for its server names only and reported read-only (O22);
- ``PermissionError`` becomes a ``permission_denied`` finding with a fix, never fatal (O7);
- cloud placeholders (OneDrive Files On-Demand, evicted iCloud files) are reported and
  never opened, so the scan does not download them;
- content reached through a link out of its content root (a skill folder symlinked to a
  dotfiles checkout) is kept but flagged ``payload.upload_only`` (never trashed).

Every content finding carries ``payload.rel``: a stable POSIX path (``vaults/<name>/..``,
``home/..``, ``codex/..``, ``appdata/..``) used by the filter and the redaction map, the
same on macOS and Windows.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from selfmcp_installer.contracts.findings import Finding, FindingKind, Sensitivity
from selfmcp_installer.contracts.state import ScanSummary
from selfmcp_installer.contracts.types import ClientId, OsName
from selfmcp_installer.paths import host
from selfmcp_installer.paths.content import OUTSIDE, content_root, outside_reason
from selfmcp_installer.paths.tables import (
    HARD_EXCLUDES,
    EnvVar,
    Resolved,
    bases,
    excluded_by,
    resolve,
    sync_root_of,
)
from selfmcp_installer.scan.options import MEMORY_OFF, OWNER_SKIP, ScanOptions
from selfmcp_installer.scan.reader import HostReader, TooLarge

NOTE_EXT = frozenset({".md", ".canvas"})
IMAGE_EXT = frozenset({".png", ".jpg", ".jpeg", ".heic", ".webp", ".tif", ".tiff", ".bmp"})
TEXT_EXT = frozenset({".md", ".txt", ".json", ".toml", ".yaml", ".yml", ".canvas"})
# Folders inside a vault that are app state, not notes.
VAULT_SKIP_DIRS = frozenset({".obsidian", ".trash", ".git", "node_modules"})
FINDINGS_FILE = "findings.jsonl"
MAX_CONFIG_BYTES = 256 * 1024 * 1024  # client config files: parsed for MCP entries only
_BASE_PREFIX: Mapping[EnvVar, str] = {
    "HOME": "home", "USERPROFILE": "home", "APPDATA": "appdata",
    "LOCALAPPDATA": "localappdata", "CODEX_HOME": "codex", "OneDrive": "onedrive"}
_APP_TOKENS: Mapping[str, str] = {
    "claude_code": "claude-code", "claude_desktop": "claude-desktop", "cursor": "cursor",
    "codex": "codex", "obsidian": "obsidian", "opencode": "opencode"}


def _key(p: Path) -> str:
    # macOS volumes and NTFS are case-insensitive by default: one vault, one key.
    return str(p).lower()


@dataclass
class ScanResult:
    os: OsName
    findings: list[Finding] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)  # plain lines, no content
    present: set[str] = field(default_factory=set)  # apps whose files were found

    def of(self, *kinds: FindingKind) -> list[Finding]:
        return [f for f in self.findings if f.kind in kinds]

    def counts(self) -> dict[str, int]:
        return dict(sorted(Counter(f.kind for f in self.findings).items()))

    def summary(self, findings_file: str = FINDINGS_FILE) -> ScanSummary:
        return ScanSummary(os=self.os, findings_file=findings_file, counts=self.counts(),
                           permission_denied=len(self.of("permission_denied")),
                           finished_at=datetime.now(UTC))

    def public_lines(self) -> list[str]:
        """The findings file: one ``Finding.public()`` JSON object per line."""
        return [json.dumps(f.public(), ensure_ascii=False, sort_keys=True)
                for f in self.findings]

    def text_inputs(self) -> list[Finding]:
        """Findings whose files the text filter reads (``payload.rel`` + ``payload.files``
        for folders). Read-only, excluded and placeholder findings are never inputs.
        Client MCP configs are not inputs (ADR 0103): their entries are migrated, values
        and all, through the MCP connect path, and the files are never uploaded. Reading
        them whole found Claude Code's own project state in ``~/.claude.json`` (hundreds
        of false "secrets", thousands of review lines), and that file changes whenever
        Claude Code runs, which would fail the upload gate."""
        kinds: tuple[FindingKind, ...] = (
            "note_file", "claude_md", "claude_skill", "claude_agent", "claude_command",
            "claude_memory", "codex_agents_md", "client_env")
        return self.of(*kinds)

    def images(self) -> list[Finding]:
        return self.of("image_file")

    def apps(self) -> list[str]:
        """Device-fact tokens of the AI apps and Obsidian found here (lowercase)."""
        found = set(self.present)
        for f in self.findings:
            if f.kind in ("obsidian_registry", "obsidian_vault"):
                found.add("obsidian")
            elif f.payload.get("app") in _APP_TOKENS:
                found.add(f.payload["app"])
        return sorted(_APP_TOKENS[a] for a in found)


@dataclass
class _Ctx:
    os: OsName
    env: Mapping[str, str]
    reader: HostReader
    bases: dict[EnvVar, Path]
    result: ScanResult
    vault_rel: dict[str, str] = field(default_factory=dict)  # vault key -> "vaults/<name>"
    denied: set[str] = field(default_factory=set)
    vault_roots: set[str] = field(default_factory=set)  # real-path keys of every vault
    real_env: dict[str, str] = field(default_factory=dict)  # env with links resolved
    options: ScanOptions = field(default_factory=ScanOptions)

    def __post_init__(self) -> None:
        self.real_env = {k: (os.path.realpath(v) if k in _BASE_PREFIX and v else v)
                         for k, v in self.env.items()}

    def add(self, kind: FindingKind, path: Path, payload: Mapping[str, Any] | None = None,
            sensitivity: Sensitivity = "none") -> None:
        self.result.findings.append(Finding(kind, path, self.os, dict(payload or {}),
                                            sensitivity))

    def rel(self, path: Path) -> str:
        """Stable logical path: the innermost vault first, then the longest base."""
        k = _key(path)
        inner = max((v for v in self.vault_rel if _under(k, v)), key=len, default=None)
        if inner is not None:
            return self.vault_rel[inner] + "/" + path.as_posix()[len(inner) + 1:]
        best: tuple[int, str] | None = None
        for var, b in self.bases.items():
            try:
                r = path.relative_to(b).as_posix()
            except ValueError:
                continue
            if best is None or len(str(b)) > best[0]:
                best = (len(str(b)), f"{_BASE_PREFIX[var]}/{r}")
        if best is None:
            return "other/" + "/".join(p for p in path.parts[1:] if p not in ("", ".", ".."))
        return best[1]

    def excluded(self, path: Path) -> bool:
        """True for a hard-excluded path, checked as written and at its real target (a
        link named ``note.md`` that points at a transcript is still a transcript)."""
        spec = excluded_by(path, self.os, self.env)
        if spec is None:
            real = self.reader.realpath(path)
            if real != path:
                spec = (excluded_by(real, self.os, self.real_env)
                        or excluded_by(real, self.os, self.env))
        if spec is None:
            return False
        if path.is_file() or not path.exists():
            self.add("excluded", path, {"reason": spec.source})
        return True

    def owner_skipped(self, path: Path, rel: str) -> bool:
        """The owner unticked ``rel`` (or a folder above it): reported, never read."""
        if not self.options.skipped(rel):
            return False
        self.add("excluded", path, {"reason": OWNER_SKIP})
        return True

    def denied_here(self, path: Path) -> None:
        if _key(path) in self.denied:
            return
        self.denied.add(_key(path))
        self.add("permission_denied", path, {"fix": host.permission_fix(self.os, path)})

    def read_text(self, path: Path, *, limit: int | None = None) -> str | None:
        """Text of ``path`` or ``None`` (reported: denied, placeholder, too large)."""
        if self.excluded(path):
            return None
        if self.reader.is_placeholder(path):
            self.add("cloud_placeholder", path)
            return None
        try:
            return self.reader.read_text(path, limit=limit)
        except PermissionError:
            self.denied_here(path)
        except TooLarge:
            self.result.warnings.append(f"skipped a file over the size limit: {path.name}")
        except OSError as e:
            self.result.warnings.append(f"could not read {path.name}: {e.strerror}")
        return None

    def walk(self, root: Path) -> Iterable[Path]:
        """Files under ``root`` (sorted), skipping hidden and app folders; excluded and
        refused folders are reported, not entered. Links are followed only while their
        real target stays inside ``root`` (no loops, nothing pulled in from outside);
        other vault roots inside ``root`` are left to their own vault."""
        real_root = _key(self.reader.realpath(root))
        yield from self._walk(root, real_root, {real_root})

    def _walk(self, d: Path, real_root: str, seen: set[str]) -> Iterable[Path]:
        try:
            children = self.reader.list_dir(d)
        except PermissionError:
            self.denied_here(d)
            return
        except OSError:
            return
        for c in children:
            if self.excluded(c):
                continue
            real = _key(self.reader.realpath(c))
            if real != real_root and not _under(real, real_root):
                self.result.warnings.append(
                    f"skipped a link that points outside the folder being scanned: {c.name}")
                continue
            if _in_hidden_dir(real[len(real_root):]):
                continue  # reached through a link into ".obsidian" or another hidden folder
            if self.reader.is_dir(c):
                if c.name in VAULT_SKIP_DIRS or c.name.startswith("."):
                    continue
                if real in seen or real in self.vault_roots:
                    continue  # a loop, a second link to one folder, or a nested vault
                seen.add(real)
                yield from self._walk(c, real_root, seen)
            elif self.reader.is_file(c):
                yield c


def _in_hidden_dir(rel_key: str) -> bool:
    """A folder of ``rel_key`` (a real path below the walk root) is hidden. Plain
    children named so are already skipped by name; this catches a link whose name is
    harmless but whose target sits in such a folder."""
    dirs = rel_key.replace("\\", "/").strip("/").split("/")[:-1]
    return any(d.startswith(".") for d in dirs)


def _under(key: str, root_key: str) -> bool:
    return key.startswith(root_key.rstrip("/\\") + "/") or key.startswith(
        root_key.rstrip("/\\") + "\\")


# ------------------------------------------------------------------- Obsidian

def _registry_vaults(ctx: _Ctx, r: Resolved) -> list[Path]:
    out: list[Path] = []
    for reg in r.matches():
        text = ctx.read_text(reg)
        if text is None:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            ctx.result.warnings.append("Obsidian vault list is not valid JSON")
            continue
        vaults = data.get("vaults") if isinstance(data, dict) else None
        paths = [str(v["path"]) for v in (vaults or {}).values()
                 if isinstance(v, dict) and isinstance(v.get("path"), str)]
        ctx.add("obsidian_registry", reg, {"vaults": len(paths), "app": "obsidian"})
        out += [Path(p) for p in paths]
    return out


def _scan_vault(ctx: _Ctx, root: Path) -> None:
    taken = set(ctx.vault_rel.values())
    name, n = root.name, 1
    rel = f"vaults/{name}"
    while rel in taken:
        n += 1
        rel = f"vaults/{name}-{n}"
    ctx.vault_rel[_key(root)] = rel
    files = notes = size = 0
    for p in ctx.walk(root):
        if ctx.owner_skipped(p, ctx.rel(p)):
            continue
        files += 1
        if ctx.reader.is_placeholder(p):
            ctx.add("cloud_placeholder", p, {"rel": ctx.rel(p)})
            continue
        try:
            size += ctx.reader.size(p)
        except PermissionError:
            ctx.denied_here(p)
            continue
        ext = p.suffix.lower()
        if ext in NOTE_EXT:
            notes += 1
            ctx.add("note_file", p, {"rel": ctx.rel(p), "vault": name},
                    "may_contain_secrets")
        elif ext in IMAGE_EXT:
            ctx.add("image_file", p, {"rel": ctx.rel(p), "vault": name}, "identity_document")
    ctx.add("obsidian_vault", root, {"name": name, "rel": rel, "files": files,
                                     "notes": notes, "bytes": size,
                                     "sync_root": sync_root_of(root, ctx.os, ctx.env)},
            "may_contain_secrets")


def _obsidian(ctx: _Ctx, by_source: Mapping[str, Resolved],
              extra_vaults: Iterable[Path]) -> None:
    roots: list[Path] = []
    if (r := by_source.get("obsidian_registry")) is not None:
        roots += _registry_vaults(ctx, r)
    if (r := by_source.get("obsidian_icloud")) is not None:
        roots += [p for p in r.matches()
                  if ctx.reader.is_dir(p) and not p.name.startswith(".")]
    roots += list(extra_vaults)
    seen: set[str] = set()
    todo: list[Path] = []
    for root in roots:
        if _key(root) in seen or ctx.excluded(root):
            continue
        seen.add(_key(root))
        if not ctx.reader.is_dir(root):
            ctx.result.warnings.append(f"listed vault folder is missing: {root.name}")
            continue
        real = _key(ctx.reader.realpath(root))
        if real in ctx.vault_roots:
            continue  # the same vault reached through a link
        ctx.vault_roots.add(real)
        todo.append(root)
    for root in todo:  # all roots known first: a parent vault skips a nested one
        _scan_vault(ctx, root)


def find_vaults(roots: Iterable[Path], reader: HostReader | None = None,
                max_depth: int = 4) -> list[Path]:
    """"Find more vaults": folders holding ``.obsidian/`` under ``roots`` (owner-picked)."""
    rd = reader or HostReader()
    out: list[Path] = []

    def go(d: Path, depth: int) -> None:
        try:
            kids = rd.list_dir(d)
        except OSError:
            return
        if any(k.name == ".obsidian" for k in kids):
            out.append(d)
            return
        if depth < max_depth:
            for k in kids:
                if not k.name.startswith(".") and rd.is_dir(k):
                    go(k, depth + 1)

    for r in roots:
        go(r, 0)
    return out


# ------------------------------------------------------------------ Claude Code

def _upload_only(ctx: _Ctx, p: Path) -> bool | None:
    """True when ``p`` (a skill folder or a content file) is reached through a link whose
    real target is outside the real path of its content root (``paths.content``): it is
    uploaded like any other content, flagged ``upload_only``, and never offered for the
    Trash (moving it would move the link target, e.g. a dotfiles checkout). ``None`` when
    the link reaches a config file, Obsidian settings or a hard exclude: not uploaded."""
    g = content_root(p, ctx.os, ctx.env, {})
    why = None if g is None else outside_reason(p, g[2], ctx.os, ctx.env)
    if g is not None and why is None:
        return False
    if why is not None and why != OUTSIDE:
        ctx.result.warnings.append(f"skipped {p.name}: {why}")
        return None
    ctx.result.warnings.append(f"{p.name} is a link to a folder outside its content "
                               "folder: uploaded, never moved to the Trash")
    return True


def _content(ctx: _Ctx, r: Resolved) -> None:
    kind = r.spec.kind
    for p in r.matches():
        if ctx.excluded(p):
            continue
        if kind == "claude_memory" and not ctx.options.include_memory:
            ctx.add("excluded", p, {"reason": MEMORY_OFF})  # the owner's choice: not read
            continue
        if ctx.reader.exists(p) and ctx.owner_skipped(p, ctx.rel(p)):
            continue
        app: dict[str, Any] = {"app": r.spec.client or "claude_code"}
        if ctx.reader.exists(p):
            flag = _upload_only(ctx, p)
            if flag is None:
                continue
            if flag:
                app["upload_only"] = True
        if kind == "claude_skill":
            if not ctx.reader.is_dir(p):
                continue
            files = [f for f in ctx.walk(p) if f.suffix.lower() in TEXT_EXT
                     and not ctx.reader.is_placeholder(f)
                     and not ctx.owner_skipped(f, ctx.rel(f))]
            ctx.add(kind, p, {**app, "name": p.name, "rel": ctx.rel(p),
                              "files": [ctx.rel(f) for f in files],
                              "paths": [str(f) for f in files]}, "may_contain_secrets")
            continue
        if not ctx.reader.is_file(p):
            continue
        if ctx.reader.is_placeholder(p):
            ctx.add("cloud_placeholder", p, {"rel": ctx.rel(p)})
            continue
        try:
            ctx.reader.size(p)
        except PermissionError:
            ctx.denied_here(p)
            continue
        payload: dict[str, Any] = {**app, "rel": ctx.rel(p)}
        if kind in ("claude_agent", "claude_command"):
            payload["name"] = p.stem
        ctx.add(kind, p, payload, "may_contain_secrets")


def _settings_env(ctx: _Ctx, r: Resolved) -> None:
    for p in r.matches():
        text = ctx.read_text(p)
        if text is None:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            ctx.result.warnings.append("Claude Code settings.json is not valid JSON")
            continue
        env = data.get("env") if isinstance(data, dict) else None
        if isinstance(env, dict) and env:
            ctx.add("client_env", p, {"client": "claude_code", "rel": ctx.rel(p),
                                      "names": sorted(map(str, env))}, "secret")


# ------------------------------------------------------------------ MCP configs

def _json_safe(entry: Any) -> Any:
    return json.loads(json.dumps(entry, default=str))


def _entries(ctx: _Ctx, path: Path, client: ClientId, scope: str,
             servers: Any, extra: Mapping[str, Any]) -> int:
    if not isinstance(servers, dict):
        return 0
    n = 0
    for name, entry in servers.items():
        if not isinstance(entry, dict):
            ctx.result.warnings.append(f"{client}: entry {name!r} is not an object")
            continue
        ctx.add("mcp_entry", path, {"client": client, "name": str(name), "scope": scope,
                                    "entry": _json_safe(entry), "rel": ctx.rel(path),
                                    "config_rel": ctx.rel(path), **extra},
                "may_contain_secrets")
        n += 1
    return n


def _project_mcp_json(ctx: _Ctx, project: Path) -> None:
    p = project / ".mcp.json"
    if not ctx.reader.is_file(p):
        return
    text = ctx.read_text(p)  # read for names only; never modified or trashed (O22)
    if text is None:
        return
    try:
        data = json.loads(text)
        names = sorted(map(str, (data.get("mcpServers") or {}).keys()))
    except (ValueError, AttributeError):
        names = []
    ctx.add("project_mcp_config", p, {"servers": names, "project": str(project)})


def _mcp(ctx: _Ctx, r: Resolved) -> None:
    client = r.spec.client
    assert client is not None
    for path in r.matches():
        # ``~/.claude.json`` also holds Claude Code's project state and grows past the
        # note limit; only its MCP entries are used, the rest is never looked at
        text = ctx.read_text(path, limit=MAX_CONFIG_BYTES)
        if text is None:
            continue
        try:
            data: Any = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
        except (ValueError, tomllib.TOMLDecodeError):
            ctx.result.warnings.append(f"{client}: config file is not valid ({path.name})")
            continue
        if not isinstance(data, dict):
            continue
        extra: dict[str, Any] = {}
        if client == "claude_desktop":
            extra["config"] = "msix" if r.spec.source == "claude_desktop_msix" else "classic"
        if client == "codex":
            n = _entries(ctx, path, client, "codex", data.get("mcp_servers"), extra)
        elif client == "opencode":
            n = _entries(ctx, path, client, "opencode", data.get("mcp"), extra)
        elif client == "claude_code":
            n = _entries(ctx, path, client, "user", data.get("mcpServers"), extra)
            projects = data.get("projects")
            for proj, pdata in (projects.items() if isinstance(projects, dict) else ()):
                if isinstance(pdata, dict):
                    n += _entries(ctx, path, client, "project", pdata.get("mcpServers"),
                                  {"project": str(proj)})
                _project_mcp_json(ctx, Path(str(proj)))
        else:
            scope = "desktop" if client == "claude_desktop" else "cursor"
            n = _entries(ctx, path, client, scope, data.get("mcpServers"), extra)
        ctx.result.present.add(client)  # the app is here even without MCP entries
        if n == 0:
            ctx.result.warnings.append(f"{client}: no MCP servers in {path.name}")


# ------------------------------------------------------------------- the scan

def _hard_excludes(ctx: _Ctx) -> None:
    for spec in HARD_EXCLUDES[ctx.os]:
        base = ctx.bases.get(spec.base)
        if base is None or not base.is_dir():
            continue
        # ``a/**`` lists folders only; ``a/**/*`` also lists the files under them.
        pattern = spec.pattern + "/*" if spec.pattern.endswith("/**") else spec.pattern
        for p in sorted(base.glob(pattern)):
            if p.is_file():
                ctx.add("excluded", p, {"reason": spec.source})


def scan(os_name: OsName, env: Mapping[str, str], *, reader: HostReader | None = None,
         extra_vaults: Iterable[Path] = (),
         options: ScanOptions | None = None) -> ScanResult:
    """Scan one computer. ``env`` is the env map of ``paths.bases``; ``extra_vaults`` are
    the folders the owner added with "find more vaults"; ``options`` the owner's choices
    (default: Claude Code memory files not moved)."""
    rd = reader or HostReader(os=os_name)
    ctx = _Ctx(os_name, env, rd, bases(os_name, env), ScanResult(os_name),
               options=options or ScanOptions())
    _hard_excludes(ctx)
    by_source = {r.spec.source: r for r in resolve(os_name, env)}
    for base in sorted({r.base for r in by_source.values()}, key=str):
        try:
            if rd.is_dir(base):
                rd.list_dir(base)
        except PermissionError:
            ctx.denied_here(base)
    _obsidian(ctx, by_source, extra_vaults)
    for r in by_source.values():
        kind = r.spec.kind
        if kind in ("obsidian_registry", "obsidian_vault"):
            continue
        if kind == "mcp_entry":
            _mcp(ctx, r)
        elif kind == "client_env":
            _settings_env(ctx, r)
        else:
            _content(ctx, r)
    _dedupe_excluded(ctx.result)
    return ctx.result


def _dedupe_excluded(res: ScanResult) -> None:
    seen: set[tuple[str, str]] = set()
    out: list[Finding] = []
    for f in res.findings:
        k = (f.kind, _key(f.source_path))
        if f.kind in ("excluded", "permission_denied", "cloud_placeholder") and k in seen:
            continue
        seen.add(k)
        out.append(f)
    res.findings[:] = out

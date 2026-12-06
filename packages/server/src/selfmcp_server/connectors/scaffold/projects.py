"""Scaffolded projects on disk: ``<data>/connectors/user/<name>/``, one git repo each
(ARCH §4.14 item 4, ADR 0057).

A project starts as a renamed copy of ``connectors/_templates/<language>``. Python copies
carry the connector SDK vendored under ``src/`` and the template's hash-pinned
``requirements.txt`` as their lock (no ``uv.lock``: its SDK path source does not exist
outside the repo); Node copies carry ``package.json`` + ``package-lock.json`` and no
``node_modules`` (the sandbox image has the template's vendored set). Paths go through the
contract validator and the notes path validator (ARCH §8.2); git runs with hooks disabled
and no user config (the notes wrapper).
"""

from __future__ import annotations

import asyncio
import io
import re
import secrets
import shutil
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from selfmcp_core.contracts.scaffold import (
    FILE_MAX_BYTES,
    PROJECT_MAX_BYTES,
    PROJECT_MAX_FILES,
    PURPOSE_MAX,
    ScaffoldLanguage,
    ScaffoldRefused,
    check_package_json,
    check_scaffold_name,
    check_scaffold_path,
)
from selfmcp_server.modules.notes.git import GitError, GitRepo
from selfmcp_server.modules.notes.paths import PathError, PathValidator

MANIFEST = "selfmcp.connector.yaml"
SKIP = {"__pycache__", "node_modules", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        "uv.lock"}
AUTHOR = "SelfMCP scaffold <noreply@selfmcp.invalid>"
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def module_name(name: str) -> str:
    return name.replace("-", "_") + "_connector"


def clean_purpose(purpose: str) -> str:
    """One line of plain text for the manifest description (shown in core frames)."""
    text = _CTRL.sub(" ", purpose).strip()[:PURPOSE_MAX]
    return text or "Connector written with the SelfMCP scaffolding tools."


@dataclass(frozen=True)
class Templates:
    root: Path  # connectors/_templates
    sdk: Path | None  # .../selfmcp_connector_sdk (package dir), vendored into python copies

    def dir(self, language: ScaffoldLanguage) -> Path:
        d = self.root / language
        if not (d / MANIFEST).is_file():
            raise ScaffoldRefused("template_missing", language)
        return d


def _copy_tree(src: Path, dst: Path) -> None:
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if any(part in SKIP for part in rel.parts) or p.is_symlink():
            continue
        target = dst / rel
        if p.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif p.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, target)


def _replace_in_files(root: Path, pairs: list[tuple[str, str]]) -> None:
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix not in (".py", ".js", ".json", ".toml", ".md", ".mjs"):
            continue
        text = p.read_text(encoding="utf-8")
        new = text
        for a, b in pairs:
            new = new.replace(a, b)
        if new != text:
            p.write_text(new, encoding="utf-8")


def render_template(t: Templates, language: ScaffoldLanguage, name: str, purpose: str,
                    dst: Path) -> None:
    """Copy and rename the template into ``dst`` (must not exist)."""
    src = t.dir(language)
    dst.mkdir(parents=True)
    _copy_tree(src, dst)
    manifest = yaml.safe_load((src / MANIFEST).read_text(encoding="utf-8"))
    title = name.replace("-", " ").capitalize()
    manifest.update({"id": name, "title": title, "description": clean_purpose(purpose),
                     "publisher": {"name": "Owner (AI-scaffolded)"}})
    if language == "python":
        mod = module_name(name)
        (dst / "src" / "example_connector").rename(dst / "src" / mod)
        _replace_in_files(dst, [("example_connector", mod), ("example-connector", name)])
        pyproject = dst / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        text = re.sub(r"\n\[tool\.uv\.sources\]\n[^\[]*", "\n", text)
        text = text.replace('"selfmcp-connector-sdk", ', "")
        pyproject.write_text(text, encoding="utf-8")
        if t.sdk is not None and t.sdk.is_dir():
            _copy_tree(t.sdk, dst / "src" / "selfmcp_connector_sdk")
        manifest["source"] = {"kind": "local", "path": name, "build": "python",
                              "lock": "requirements.txt"}
        ep = manifest.get("entrypoint") or {}
        ep["args"] = ["-m", mod, *[a for a in ep.get("args", [])[2:]]]
        manifest["entrypoint"] = ep
    else:
        _replace_in_files(dst, [("example-node-connector", name)])
        manifest["source"] = {"kind": "local", "path": name, "build": "node",
                              "lock": "package-lock.json"}
    header = ("# AI-scaffolded connector (trust: ai). Effects not listed are `send`; "
              "egress stays none unless the owner approves more.\n")
    (dst / MANIFEST).write_text(header + yaml.safe_dump(manifest, sort_keys=False),
                                encoding="utf-8")
    readme = dst / "README.md"
    readme.write_text(f"# {title}\n\n{clean_purpose(purpose)}\n\n"
                      "Written with the SelfMCP scaffolding tools. Run its tests with "
                      "`connectors_test`; install with `connectors_install` (the owner "
                      "approves the full diff).\n", encoding="utf-8")


class ProjectFiles:
    """One project folder + its git repo."""

    def __init__(self, root: Path, name: str, *, git_bin: str = "git") -> None:
        self.name = check_scaffold_name(name)
        self.dir = root / name
        self.git = GitRepo(self.dir, git_bin=git_bin)
        self.paths = PathValidator(self.dir)

    def exists(self) -> bool:
        return (self.dir / MANIFEST).is_file()

    async def init(self, message: str) -> str:
        await self.git.ensure()
        sha = await self.git.head()
        assert sha
        head = sha
        out = await self.git.run("status", "--porcelain")
        if out.strip():
            await self.git.run("add", "-A")
            await self.git.run("commit", "-q", "--no-verify", "-m", message,
                               f"--author={AUTHOR}")
            head = await self.git.head() or sha
        return head

    def check_path(self, path: str) -> str:
        rel = check_scaffold_path(path)
        try:
            rel = self.paths.normalize(rel)
            self.paths.resolve(rel)
        except PathError as e:
            raise ScaffoldRefused("bad_path", str(e)) from None
        return rel

    def files(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for p in self.dir.rglob("*"):
            rel = p.relative_to(self.dir)
            if rel.parts[0] == ".git" or not p.is_file() or p.is_symlink():
                continue
            out[rel.as_posix()] = p.stat().st_size
        return out

    async def write(self, path: str, content: str) -> tuple[str, int]:
        rel = self.check_path(path)
        data = content.encode("utf-8")
        if len(data) > FILE_MAX_BYTES:
            raise ScaffoldRefused("too_large", f"{rel}: more than {FILE_MAX_BYTES} bytes")
        if rel.rsplit("/", 1)[-1] == "package.json":
            check_package_json(content)
        if rel == MANIFEST:
            check_manifest_text(content)
        if rel.rsplit("/", 1)[-1] == "requirements.txt":
            check_requirements_text(content)
        sizes = self.files()
        sizes[rel] = len(data)
        if len(sizes) > PROJECT_MAX_FILES or sum(sizes.values()) > PROJECT_MAX_BYTES:
            raise ScaffoldRefused("too_large", "project over 200 files or 5 MiB")
        target = self.paths.resolve(rel)
        await asyncio.to_thread(_write_atomic, target, data)
        try:
            sha = await self.git.commit_paths([rel], author=AUTHOR, message=f"write {rel}")
        except GitError as e:
            raise ScaffoldRefused("git_failed", str(e)[:200]) from None
        head = sha or await self.git.head()
        assert head
        return head, len(data)

    async def diff_since(self, base: str | None) -> str:
        if base is None:
            empty = (await self.git.run("hash-object", "-t", "tree", "--stdin",
                                        stdin=b"")).strip()
            return await self.git.run("diff", "--no-color", "--no-ext-diff", empty, "HEAD")
        return await self.git.run("diff", "--no-color", "--no-ext-diff", base, "HEAD")

    def tarball(self) -> bytes:
        """Deterministic tar.gz of the working tree (no .git): what tests and installs see."""
        from selfmcp_server.connectors.runner import pack_dir

        return pack_dir(self.dir)

    def manifest(self) -> dict[str, Any]:
        doc = yaml.safe_load((self.dir / MANIFEST).read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ScaffoldRefused("bad_manifest", "not a mapping")
        return doc


TEST_SKIP = frozenset({".git", "__pycache__", ".venv", "node_modules", ".pytest_cache",
                       ".mypy_cache", ".ruff_cache"})


def pack_for_tests(src: Path) -> bytes:
    """Deterministic tar.gz of a project *with* its tests (``runner.pack_dir`` leaves
    ``tests/`` out of installs); for the sandbox only."""
    import gzip

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for p in sorted(src.rglob("*")):
            rel = p.relative_to(src)
            if any(part in TEST_SKIP for part in rel.parts) or p.is_symlink() \
                    or not p.is_file():
                continue
            info = tarfile.TarInfo(rel.as_posix())
            info.size, info.mode, info.mtime = p.stat().st_size, 0o644, 0
            with p.open("rb") as fh:
                tar.addfile(info, fh)
    return gzip.compress(raw.getvalue(), mtime=0)


def _write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".selfmcp-{secrets.token_hex(8)}.tmp")
    tmp.write_bytes(data)
    tmp.replace(target)


def check_manifest_text(text: str) -> None:
    """What the model may not put in an ``ai`` manifest: a non-local source, a Dockerfile
    build, install scripts, or a trust claim (trust always comes from the origin)."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ScaffoldRefused("bad_manifest", "not YAML") from None
    if not isinstance(doc, dict):
        raise ScaffoldRefused("bad_manifest", "not a mapping")
    src = doc.get("source") or {}
    if not isinstance(src, dict) or src.get("kind") != "local":
        raise ScaffoldRefused("bad_manifest", "source.kind must stay local")
    if src.get("build") == "dockerfile":
        raise ScaffoldRefused("no_builds_for_ai", "Dockerfile builds")
    if src.get("install_scripts"):
        raise ScaffoldRefused("install_script", "install_scripts")
    if "trust" in doc or "trust" in src:
        raise ScaffoldRefused("bad_manifest", "trust is derived from the source")


_PIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?==[A-Za-z0-9.+!_-]+"
                     r"(\s*;[^@]*)?$")
_HASH_RE = re.compile(r"^--hash=sha256:[0-9a-f]{64}$")


def check_requirements_text(text: str) -> None:
    """An ``ai`` project's ``requirements.txt``: every line one ``name==version`` pin with
    at least one ``--hash=sha256:``; no option lines (``-i``, ``--index-url``,
    ``--extra-index-url``, ``-f``, ``-e``, ``-r``, ``-c``, ...), no URLs or direct refs."""
    logical: list[str] = []
    buf = ""
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).rstrip()
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        if buf.strip():
            logical.append(buf.strip())
        buf = ""
    if buf.strip():
        logical.append(buf.strip())
    for line in logical:
        if line.startswith("-"):
            raise ScaffoldRefused("bad_requirements", f"option line not allowed: {line[:60]}")
        spec, sep, rest = line.partition(" --")
        opts = [f"--{o.strip()}" for o in rest.split(" --")] if sep else []
        if "://" in spec or not _PIN_RE.match(spec.strip()):
            raise ScaffoldRefused("bad_requirements",
                                  f"needs an exact name==version pin: {spec[:60]}")
        if not opts or not all(_HASH_RE.match(o) for o in opts):
            raise ScaffoldRefused("bad_requirements",
                                  f"needs --hash=sha256:... and nothing else: {spec[:60]}")


def check_tarball(data: bytes, *, max_bytes: int, max_files: int = 2000) -> dict[str, bytes]:
    """Members of an uploaded tar.gz: regular files only, safe relative paths."""
    if len(data) > max_bytes:
        raise ScaffoldRefused("too_large", "tarball")
    out: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for m in tar.getmembers():
                name = m.name[2:] if m.name.startswith("./") else m.name
                parts = name.split("/")
                if m.isdir() or not name:
                    continue
                if name.startswith("/") or ".." in parts or "\\" in name or "\x00" in name:
                    raise ScaffoldRefused("bad_path", name[:200])
                if not m.isfile():
                    raise ScaffoldRefused("bad_path", f"not a regular file: {name[:200]}")
                total += m.size
                if len(out) >= max_files or total > max_bytes * 8:
                    raise ScaffoldRefused("too_large", "tarball contents")
                fh = tar.extractfile(m)
                out[name] = fh.read() if fh else b""
    except tarfile.TarError:
        raise ScaffoldRefused("bad_tarball", "not a tar archive") from None
    return out

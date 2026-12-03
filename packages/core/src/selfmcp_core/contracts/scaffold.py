"""AI-scaffold tools, ``selfmcp connector push``, Dockerfile builds, third-party OCI
registries and the M4 launchers (PLAN M4; ARCH §4.4, §4.14 #3-#4; ADR 0020 #15/#36/#38,
ADR 0050).

Pure types, tool definitions as data and pure validators. The implementation is
``selfmcp_server.connectors.scaffold`` (WS-Scaffold) and the orchestrator build path
(WS-Sources).
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.tools import ToolDef
from selfmcp_core.contracts.types import Effect

# ------------------------------------------------------------------ limits (ADR 0020)

ScaffoldLanguage = Literal["python", "node"]
SCAFFOLD_LANGUAGES: tuple[ScaffoldLanguage, ...] = ("python", "node")
SCAFFOLD_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
SCAFFOLD_ROOT = "connectors/user"  # under the data dir; one git repo per connector
PURPOSE_MAX = 200
FILE_MAX_BYTES = 256 * 1024
PROJECT_MAX_BYTES = 5 * 1024 * 1024
PROJECT_MAX_FILES = 200
TEST_TIMEOUT_S = 120
TEST_MEMORY_MB = 256
TEST_RUNS_PER_HOUR = 10  # per connection (#36)
PUSH_MAX_BYTES = 20 * 1024 * 1024  # ``selfmcp connector push`` tarball (= M2a local cap)

# Never written by ``connectors_write_file`` for an ``ai`` source: no image builds and no
# install-time code (ADR 0020 #15). Compared case-insensitively on the base name.
AI_FORBIDDEN_NAMES: frozenset[str] = frozenset({
    "dockerfile", "containerfile", ".dockerignore", ".npmrc", ".yarnrc", ".yarnrc.yml",
    "pip.conf", "setup.py", "binding.gyp", ".pnpmfile.cjs",
})
NPM_INSTALL_HOOKS: frozenset[str] = frozenset({
    "preinstall", "install", "postinstall", "prepare", "prepublish", "preprepare",
    "postprepare",
})


class ScaffoldRefused(ValueError):
    """A write or build the rules forbid; ``code`` is stable for the model and the panel."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def check_scaffold_name(name: str) -> str:
    if not SCAFFOLD_NAME_RE.fullmatch(name):
        raise ScaffoldRefused("bad_name", "lowercase letters, digits and -, 2-32 chars")
    return name


def check_scaffold_path(path: str) -> str:
    """Relative POSIX path inside the project. The notes path validator (ARCH §8.2) runs on
    top of this in the server; this part is what every caller must agree on."""
    if not path or "\\" in path or "\x00" in path or path.startswith("/"):
        raise ScaffoldRefused("bad_path", path[:200])
    norm = posixpath.normpath(path)
    parts = norm.split("/")
    if norm != path or any(p in ("", ".", "..") or p.startswith(".git") for p in parts):
        raise ScaffoldRefused("bad_path", path[:200])
    if parts[-1].lower() in AI_FORBIDDEN_NAMES or parts[-1].lower().startswith("dockerfile"):
        raise ScaffoldRefused("forbidden_file", parts[-1])
    return norm


def check_package_json(text: str) -> None:
    """``ai`` sources: no npm lifecycle hooks that run at install (ADR 0020 #15)."""
    try:
        doc = json.loads(text)
    except ValueError:
        raise ScaffoldRefused("bad_package_json", "not JSON") from None
    scripts = doc.get("scripts") if isinstance(doc, dict) else None
    if isinstance(scripts, dict) and (hooks := sorted(NPM_INSTALL_HOOKS & set(scripts))):
        raise ScaffoldRefused("install_script", ", ".join(hooks))


def scaffold_effect(tool: str, *, tainted: bool) -> Effect:
    """Effective effect of a scaffold tool: writes count as ``send`` under taint, so they
    become drafts (ADR 0020 #15)."""
    base = SCAFFOLD_EFFECTS[tool]
    return "send" if tainted and base == "write" else base


# ------------------------------------------------------------------ tool definitions

_NAME = {"type": "string", "pattern": SCAFFOLD_NAME_RE.pattern}
SCAFFOLD_EFFECTS: Mapping[str, Effect] = {
    "connectors_scaffold": "write",
    "connectors_write_file": "write",
    "connectors_test": "write",  # runs AI-written code (no network); quota, not read-only
    "connectors_install": "send",  # always a draft; approval shows the full diff
}
SCAFFOLD_TOOLS: tuple[ToolDef, ...] = (
    ToolDef("connectors_scaffold",
            "SelfMCP: start a new connector the owner asked for, from a template. Creates "
            "a private project; nothing runs or installs.",
            {"type": "object", "additionalProperties": False, "required": ["name", "language",
                                                                            "purpose"],
             "properties": {"name": _NAME, "language": {"enum": list(SCAFFOLD_LANGUAGES)},
                            "purpose": {"type": "string", "maxLength": PURPOSE_MAX}}},
            effect="write"),
    ToolDef("connectors_write_file",
            "SelfMCP: write one file of a scaffolded connector. No Dockerfiles, no install "
            "scripts.",
            {"type": "object", "additionalProperties": False,
             "required": ["name", "path", "content"],
             "properties": {"name": _NAME, "path": {"type": "string", "maxLength": 200},
                            "content": {"type": "string", "maxLength": FILE_MAX_BYTES}}},
            effect="write"),
    ToolDef("connectors_test",
            "SelfMCP: run the tests of a scaffolded connector with no network "
            f"({TEST_TIMEOUT_S} s, {TEST_RUNS_PER_HOUR} runs per hour). Returns the log.",
            {"type": "object", "additionalProperties": False, "required": ["name"],
             "properties": {"name": _NAME}},
            effect="write", long_running=True),
    ToolDef("connectors_install",
            "SelfMCP: ask the owner to install a scaffolded connector. Creates a DRAFT the "
            "owner approves with the full diff; it is not installed until then.",
            {"type": "object", "additionalProperties": False, "required": ["name"],
             "properties": {"name": _NAME}},
            effect="send"),
)


# ------------------------------------------------------------------ results and service

ScaffoldTestStatus = Literal["passed", "failed", "timeout", "error", "quota"]


@dataclass(frozen=True)
class ScaffoldProject:
    name: str
    language: ScaffoldLanguage
    head_sha: str  # git commit of the project repo
    approved_sha: str | None  # last version the owner installed
    created_at: datetime
    principal_id: str = "owner"


@dataclass(frozen=True)
class WriteResult:
    name: str
    path: str
    sha: str  # commit
    bytes: int


@dataclass(frozen=True)
class ScaffoldTestRun:
    name: str
    status: ScaffoldTestStatus
    log: str  # scrubbed, cut to 20 kB
    duration_ms: int
    runs_left_this_hour: int


class ScaffoldSandbox(Protocol):
    """Runs a project's tests in a runner with ``network: none`` (orchestrator), offline
    dependencies only (template vendored set or an owner-approved lockfile cache)."""

    async def run(self, project_dir: str, language: ScaffoldLanguage, *, timeout_s: int,
                  memory_mb: int) -> tuple[ScaffoldTestStatus, str, int]: ...


class ScaffoldService(Protocol):
    async def scaffold(self, name: str, language: ScaffoldLanguage, purpose: str, *,
                       principal_id: str, connection_id: str | None) -> ScaffoldProject: ...
    async def write_file(self, name: str, path: str, content: str, *,
                         principal_id: str) -> WriteResult: ...
    async def test(self, name: str, *, connection_id: str | None) -> ScaffoldTestRun: ...
    async def install(self, name: str, *, principal_id: str,
                      connection_id: str | None) -> str: ...  # draft id
    async def push(self, tarball: bytes, *, principal_id: str) -> str:
        """``selfmcp connector push <dir>``: trust ``user`` (not ``ai``); returns the
        review link id. Install scripts stay a review item for ``user``."""
        ...


# ------------------------------------------------------------------ sources (WS-Sources)

# Launchers accepted by the closed grammar from M4 on (ARCH §4.14, ADR 0020 #14).
M4_LAUNCHERS: Mapping[str, Literal["npm", "pypi"]] = {
    "pnpm dlx": "npm", "bunx": "npm", "pipx run": "pypi",
}
OCI_DEFAULT_REGISTRIES: tuple[str, ...] = ("ghcr.io",)  # the GHCR mirror allow-list
BUILD_TIMEOUT_S = 900
BUILD_MEMORY_MB = 1024


def oci_registry(image: str) -> str:
    """Registry host of an image reference (Docker rules: no dot/colon/localhost in the first
    component = Docker Hub)."""
    ref = image.split("@", 1)[0]
    first, _, rest = ref.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return first.lower()
    return "docker.io"


def registry_allowed(image: str, approved: Sequence[str]) -> bool:
    """Third-party registries need the owner's explicit OK (``registry.allow``)."""
    host = oci_registry(image)
    return host in OCI_DEFAULT_REGISTRIES or host in approved


@dataclass(frozen=True)
class BuildRequest:
    """A Dockerfile build (rootless BuildKit, explicit ``connector.build`` approval). Never
    for ``ai`` sources. The context is the pinned git commit or local tarball."""

    connector_id: str
    context_sha256: str
    dockerfile: str = "Dockerfile"
    target: str | None = None
    build_args: Mapping[str, str] | None = None  # non-secret only


@dataclass(frozen=True)
class BuildResult:
    image_digest: str
    log: str  # scrubbed
    duration_s: int


class ImageBuilder(Protocol):
    async def build(self, request: BuildRequest, *, approval: Any) -> BuildResult: ...

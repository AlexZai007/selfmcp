"""Per-instance run settings: what a local client config can set for one MCP (ADR 0100).

A local MCP entry is ``command + args + env`` plus whatever files those point at. On the
server the manifest holds the package and its defaults; ``RunConf`` holds what one copy
(instance) of it runs with: its own args, plain env values, env values kept in the vault
(slot names only), config files mounted read-only under ``/config`` and a persistent data
folder. Stored in the instance config under ``RUN_KEY``; never holds a secret value: a
secret file or env value lives in the vault, bound to the instance's slot.

Pure functions, no I/O: shared by inference, the registry, the panel and the orchestrator
mapping.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from selfmcp_core.connectors.secretscan import is_secret, secret_name, secret_value_reason

RUN_KEY = "__run"  # key in the instance config
FILES_DIR = "/config"  # read-only tmpfs in the runner, filled by the bridge before start
DATA_DIR = "/data/mcp"  # the MCP's own writable folder (a volume): HOME points here
DATA_VOLUME = "mcpdata"
DATA_VOLUME_MB = 1024
MAX_FILES = 8
MAX_FILE_BYTES = 64 * 1024  # one env string per file (base64) stays under 128 KB
MAX_ARGS = 60
MAX_ENV = 48
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
RESERVED_ENV = frozenset({"HOME", "PATH", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy",
                          "https_proxy", "NO_PROXY", "no_proxy", "NODE_USE_ENV_PROXY",
                          "PYTHONPATH"})
_FILE_PATH = re.compile(r"^/config/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){0,3}$")
# what a local path to a config file looks like (a path ending in a file name with one
# of these extensions); anything else (a folder, a program) stays on the device
CONFIG_EXTS = (".json", ".jsonc", ".json5", ".yaml", ".yml", ".toml", ".ini", ".cfg",
               ".conf", ".env", ".txt", ".pem", ".key", ".crt", ".cer", ".p12", ".xml",
               ".properties", ".credentials")
_LOCAL_PATH = re.compile(r"^(?:~|\.{1,2}/|/|[A-Za-z]:[\\/]|\\\\|\$HOME/|\$\{HOME\}/)")


class RunConfError(ValueError):
    """A run setting the owner (or their AI) gave is not usable; the text says why and
    what to do, in plain words."""


@dataclass(frozen=True)
class RunFile:
    path: str  # under /config
    secret: bool = False  # content in the vault (slot ``slot``)
    content: str | None = None  # plain files only
    slot: str | None = None

    def public(self) -> dict[str, Any]:
        d: dict[str, Any] = {"path": self.path, "secret": self.secret}
        if self.secret:
            d["slot"] = self.slot or file_slot(self.path)
        else:
            d["content"] = self.content or ""
        return d


@dataclass(frozen=True)
class RunConf:
    args: tuple[str, ...] | None = None  # None: the manifest's args
    env: Mapping[str, str] = field(default_factory=dict)  # plain values
    secret_env: Mapping[str, str] = field(default_factory=dict)  # ENV -> vault slot
    files: tuple[RunFile, ...] = ()

    @property
    def empty(self) -> bool:
        return self.args is None and not self.env and not self.secret_env and not self.files

    def slots(self) -> frozenset[str]:
        """Vault slots this copy reads (secret env values and secret files)."""
        return frozenset([*self.secret_env.values(),
                          *(f.slot or file_slot(f.path) for f in self.files if f.secret)])

    def to_config(self) -> dict[str, Any]:
        d: dict[str, Any] = {}
        if self.args is not None:
            d["args"] = list(self.args)
        if self.env:
            d["env"] = dict(self.env)
        if self.secret_env:
            d["secret_env"] = dict(self.secret_env)
        if self.files:
            d["files"] = [f.public() for f in self.files]
        return d


def file_slot(path: str) -> str:
    """Vault slot of a secret file: ``file_<name>`` from its path."""
    base = re.sub(r"[^a-z0-9]+", "_", path.removeprefix(FILES_DIR + "/").lower()).strip("_")
    return ("file_" + (base or "config"))[:40]


def env_slot(env: str) -> str:
    return ("env_" + re.sub(r"[^a-z0-9]+", "_", env.lower()).strip("_"))[:40]


def check_path(path: str) -> str:
    p = path.strip()
    if not p.startswith("/"):
        p = f"{FILES_DIR}/{p}"
    if not _FILE_PATH.match(p) or ".." in p.split("/"):
        raise RunConfError(f"A file goes under {FILES_DIR}/ with a plain name, for example "
                           f"{FILES_DIR}/accounts.json (got {path[:80]!r}).")
    return p


def check_env_name(name: str) -> str:
    if not ENV_RE.match(name):
        raise RunConfError(f"{name[:64]!r} is not an environment variable name: use "
                           "letters, digits and _, not starting with a digit.")
    if name in RESERVED_ENV or name.startswith("SELFMCP_"):
        raise RunConfError(f"{name} is set by SelfMCP itself and cannot be changed.")
    return name


def check_content(path: str, content: str) -> str:
    if not isinstance(content, str):
        raise RunConfError(f"The content of {path} must be text.")
    if len(content.encode()) > MAX_FILE_BYTES:
        raise RunConfError(f"{path} is larger than {MAX_FILE_BYTES // 1024} KB; config "
                           "files are small, larger data goes in the MCP's data folder.")
    if "\x00" in content:
        raise RunConfError(f"{path} is not a text file.")
    return content


def from_config(config: Mapping[str, Any] | None) -> RunConf:
    """The stored run settings of an instance (tolerant: bad parts are dropped)."""
    raw = (config or {}).get(RUN_KEY)
    if not isinstance(raw, Mapping):
        return RunConf()
    args = raw.get("args")
    files: list[RunFile] = []
    for f in raw.get("files") or []:
        if not isinstance(f, Mapping) or not isinstance(f.get("path"), str):
            continue
        sec = bool(f.get("secret"))
        files.append(RunFile(path=str(f["path"]), secret=sec,
                             content=None if sec else str(f.get("content") or ""),
                             slot=str(f.get("slot") or file_slot(str(f["path"])))
                             if sec else None))
    env_raw, senv_raw = raw.get("env"), raw.get("secret_env")
    env: Mapping[str, Any] = env_raw if isinstance(env_raw, Mapping) else {}
    senv: Mapping[str, Any] = senv_raw if isinstance(senv_raw, Mapping) else {}
    return RunConf(args=tuple(str(a) for a in args) if isinstance(args, list) else None,
                   env={str(k): str(v) for k, v in env.items()},
                   secret_env={str(k): str(v) for k, v in senv.items()},
                   files=tuple(files))


def secret_values_in(text: str) -> list[str]:
    """Secret-looking values inside a config file (for the log scrubber and the "this file
    holds secrets" decision): values of secret-named keys in JSON/YAML/TOML/INI/.env-like
    text, and any token-, key- or password-looking value."""
    found: list[str] = []

    def walk(node: Any, key: str | None) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str | int) and not isinstance(node, bool):
            s = str(node)
            if s and is_secret(key, s):
                found.append(s)

    try:
        walk(json.loads(text), None)
    except ValueError:
        for line in text.splitlines():
            m = re.match(r"^\s*(?:export\s+)?[\"']?([A-Za-z0-9_.\-]+)[\"']?\s*[:=]\s*(.+?)\s*,?$",
                         line)
            if not m:
                continue
            key, val = m.group(1), m.group(2).strip().strip("\"'")
            if val and (secret_name(key) or secret_value_reason(val)):
                found.append(val)
    if "PRIVATE KEY-----" in text:
        found.append(text.strip())
    return [v for v in dict.fromkeys(found) if len(v) >= 4]


def has_secrets(text: str) -> bool:
    return bool(secret_values_in(text))


# ------------------------------------------------------------------ local file references

@dataclass(frozen=True)
class FileNeed:
    """A file a pasted entry points at on the owner's computer: ``local`` as written in
    the entry, ``path`` where it is mounted in the runner, ``where`` = ``arg`` or
    ``env:NAME``."""

    local: str
    path: str
    where: str

    def public(self) -> dict[str, str]:
        return {"local": self.local, "path": self.path, "where": self.where}


def local_file(value: str) -> bool:
    """A path on the owner's computer that names a config-like file."""
    v = value.strip()
    if not v or " " in v.strip() or not _LOCAL_PATH.match(v):
        return False
    base = re.split(r"[\\/]", v)[-1].lower()
    return bool(base) and (base.endswith(CONFIG_EXTS) or base.startswith(".env"))


def target_for(local: str, taken: set[str]) -> str:
    base = re.split(r"[\\/]", local.strip())[-1]
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base).strip("._") or "config"
    stem, ext = posixpath.splitext(base)
    out, n = f"{FILES_DIR}/{base}", 2
    while out in taken:
        out, n = f"{FILES_DIR}/{stem}_{n}{ext}", n + 1
    taken.add(out)
    return out


def rewrite_files(args: Sequence[str], env: Mapping[str, str]
                  ) -> tuple[list[str], dict[str, str], list[FileNeed]]:
    """Replace local config-file paths in args (``x``, ``--flag=x``) and env values with
    their mount path under ``/config``; the same local path maps to one file."""
    taken: set[str] = set()
    by_local: dict[str, str] = {}
    needs: list[FileNeed] = []

    def swap(value: str, where: str) -> str:
        if value not in by_local:
            by_local[value] = target_for(value, taken)
            needs.append(FileNeed(value, by_local[value], where))
        return by_local[value]

    out_args: list[str] = []
    for a in args:
        flag, eq, val = a.partition("=")
        if a.startswith("-") and eq and local_file(val):
            out_args.append(f"{flag}={swap(val, 'arg')}")
        elif not a.startswith("-") and local_file(a):
            out_args.append(swap(a, "arg"))
        else:
            out_args.append(a)
    out_env = {k: (swap(v, f"env:{k}") if local_file(v) else v) for k, v in env.items()}
    return out_args, out_env, needs


def match_file(needs: Sequence[Mapping[str, Any]], given: str) -> str | None:
    """Mount path of the need a given file name/path refers to: the local path as written,
    the mount path, or the same base name."""
    g = given.strip()
    for n in needs:
        if g in (n.get("local"), n.get("path")):
            return str(n.get("path"))
    gb = re.split(r"[\\/]", g)[-1]
    hits = [n for n in needs if re.split(r"[\\/]", str(n.get("local")))[-1] == gb]
    return str(hits[0].get("path")) if len(hits) == 1 else None


__all__ = ["DATA_DIR", "DATA_VOLUME", "DATA_VOLUME_MB", "FILES_DIR", "MAX_FILES",
           "MAX_FILE_BYTES", "RUN_KEY", "FileNeed", "RunConf", "RunConfError", "RunFile",
           "check_content", "check_env_name", "check_path", "env_slot", "file_slot",
           "from_config", "has_secrets", "local_file", "match_file", "rewrite_files",
           "secret_values_in"]

"""Install step, run inside the one-shot install container (ARCH §4.4, §4.8).

Input: ``/src/spec.json`` (``SELFMCP_INSTALL_SPEC_FILE``; or ``SELFMCP_INSTALL_SPEC`` JSON),
written by the orchestrator from a validated spec, plus ``/src/source.tar.gz`` for local.
Output: the artifact under ``/app`` (a named volume the run container mounts read-only)
and one line ``SELFMCP_INSTALL_RESULT {...}`` with the pin and the lockfile text.

Package code never runs here unless the owner approved install scripts:
npm uses ``--ignore-scripts``, pip-style installs use ``--only-binary :all:`` (no sdist
builds). No Dockerfile builds (M4).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

APP = Path(os.environ.get("SELFMCP_INSTALL_ROOT", "/app"))
SOURCE_TARBALL = Path("/src/source.tar.gz")
RESULT_PREFIX = "SELFMCP_INSTALL_RESULT "
LOCK_TEXT_MAX = 2 * 1024 * 1024
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GIT_URL_RE = re.compile(r"^(https?|ssh)://[A-Za-z0-9._~%@:\[\]-]+(/[A-Za-z0-9._~%/+-]*)?$")


class InstallError(Exception):
    pass


def sh(*cmd: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    full_env = {**os.environ, **(env or {})}
    proc = subprocess.run(list(cmd), cwd=cwd, env=full_env, capture_output=True, text=True,  # noqa: S603
                          check=False)
    sys.stderr.write(proc.stdout[-20000:] + proc.stderr[-20000:])
    if proc.returncode != 0:
        raise InstallError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed ({proc.returncode})")
    return proc.stdout


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def write_files(dest: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        if "/" in name or name.startswith("."):
            raise InstallError(f"file name not allowed: {name}")
        (dest / name).write_text(text)


def npm_install(dest: Path, spec: dict[str, Any], frozen: bool) -> Path:
    env = {"npm_config_update_notifier": "false", "npm_config_fund": "false",
           "npm_config_audit": "false", "npm_config_cache": "/tmp/npm-cache"}  # noqa: S108
    if spec.get("registry_url"):
        env["npm_config_registry"] = spec["registry_url"]
    if os.environ.get("HTTP_PROXY"):
        env["npm_config_proxy"] = env["npm_config_https_proxy"] = os.environ["HTTP_PROXY"]
    flags = [] if spec.get("allow_scripts") else ["--ignore-scripts"]
    if frozen:
        sh("npm", "ci", *flags, cwd=dest, env=env)
    else:
        sh("npm", "install", *flags, cwd=dest, env=env)
    return dest / "package-lock.json"


def pip_install(dest: Path, spec: dict[str, Any], requirements: Path) -> Path:
    env = {"UV_CACHE_DIR": "/tmp/uv-cache", "UV_PYTHON_DOWNLOADS": "never"}  # noqa: S108
    if spec.get("index_url"):
        env["UV_DEFAULT_INDEX"] = spec["index_url"]
    venv = APP / "venv"
    sh("uv", "venv", "--python", sys.executable, str(venv), env=env)
    binary = [] if spec.get("allow_scripts") else ["--only-binary", ":all:"]
    hashes = ["--require-hashes"] if "--hash=" in requirements.read_text() else []
    sh("uv", "pip", "install", "--python", str(venv / "bin" / "python"), *binary, *hashes,
       "-r", str(requirements), env=env, cwd=dest)
    lock = dest / "requirements.lock"
    lock.write_text(sh("uv", "pip", "freeze", "--python", str(venv / "bin" / "python"), env=env))
    return lock


def install_npm(spec: dict[str, Any]) -> tuple[Path, str]:
    dest = APP / "pkg"
    dest.mkdir(parents=True, exist_ok=True)
    files = spec.get("files") or {}
    if files:
        write_files(dest, files)
        lock = npm_install(dest, spec, frozen="package-lock.json" in files)
    else:
        pkg = {"name": "selfmcp-connector", "private": True,
               "dependencies": {spec["identifier"]: spec["version"]}}
        (dest / "package.json").write_text(json.dumps(pkg, indent=2))
        lock = npm_install(dest, spec, frozen=False)
    return lock, f"npm:{spec['identifier']}@{spec['version']}"


def install_pypi(spec: dict[str, Any]) -> tuple[Path, str]:
    dest = APP / "pkg"
    dest.mkdir(parents=True, exist_ok=True)
    files = spec.get("files") or {}
    req = dest / "requirements.txt"
    if "requirements.txt" in files:
        req.write_text(files["requirements.txt"])
    else:
        req.write_text(f"{spec['identifier']}=={spec['version']}\n")
    return pip_install(dest, spec, req), f"pypi:{spec['identifier']}=={spec['version']}"


def build_source(src: Path, spec: dict[str, Any]) -> Path:
    build = spec.get("build")
    if build == "node":
        if not (src / "package-lock.json").exists():
            raise InstallError("node build needs package-lock.json")
        return npm_install(src, spec, frozen=True)
    if build == "python":
        req = src / "requirements.txt"
        if not req.exists():
            if (src / "uv.lock").exists():
                req.write_text(sh("uv", "export", "--frozen", "--no-dev", "--no-emit-project",
                                  "--no-header", "--format", "requirements-txt", cwd=src,
                                  env={"UV_CACHE_DIR": "/tmp/uv-cache"}))  # noqa: S108
            else:
                req.write_text("")
        if req.read_text().strip():
            return pip_install(src, spec, req)
        lock = src / "requirements.lock"
        lock.write_text("")
        return lock
    raise InstallError(f"unsupported build kind: {build!r}")


def install_git(spec: dict[str, Any]) -> tuple[Path, str]:
    commit = spec.get("commit", "")
    if not SHA_RE.match(commit):
        raise InstallError("git sources are pinned by a full commit SHA")
    url = str(spec["url"])
    if not GIT_URL_RE.match(url):  # re-checked here: never an option, never ext::/file://
        raise InstallError("git url must be http(s):// or ssh://")
    src = APP / "src"
    sh("git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
       "-c", "protocol.http.allow=always", "-c", "protocol.ssh.allow=always",
       "clone", "--no-checkout", "--quiet", "--", url, str(src),
       env={"GIT_TERMINAL_PROMPT": "0"})
    sh("git", "-c", "advice.detachedHead=false", "checkout", "--quiet", commit, cwd=src)
    head = sh("git", "rev-parse", "HEAD", cwd=src).strip()
    if head != commit:
        raise InstallError("checked-out commit differs from the pin")
    sh("rm", "-rf", str(src / ".git"))
    return build_source(src, spec), f"git:{commit}"


def install_local(spec: dict[str, Any]) -> tuple[Path, str]:
    digest = sha256_file(SOURCE_TARBALL)
    if digest != spec.get("source_sha256"):
        raise InstallError("source tarball digest differs from the pin")
    src = APP / "src"
    src.mkdir(parents=True, exist_ok=True)
    with tarfile.open(SOURCE_TARBALL) as tar:
        tar.extractall(src, filter="data")
    return build_source(src, spec), f"local:{digest}"


def run(spec: dict[str, Any]) -> dict[str, Any]:
    kind = spec.get("kind")
    handlers = {"npm": install_npm, "pypi": install_pypi, "git": install_git,
                "local": install_local}
    if kind not in handlers:
        raise InstallError(f"unsupported source kind: {kind!r}")
    lock, base_pin = handlers[kind](spec)
    lock_text = lock.read_text() if lock.exists() else ""
    lock_sha = hashlib.sha256(lock_text.encode()).hexdigest()
    return {"pin": f"{base_pin}+lock:{lock_sha}", "lock_name": lock.name,
            "lock_sha256": lock_sha, "lock_text": lock_text[:LOCK_TEXT_MAX],
            "lock_truncated": len(lock_text) > LOCK_TEXT_MAX}


def main() -> None:
    try:
        spec_file = os.environ.get("SELFMCP_INSTALL_SPEC_FILE")
        spec = json.loads(Path(spec_file).read_text() if spec_file
                          else os.environ["SELFMCP_INSTALL_SPEC"])
        result: dict[str, Any] = {"ok": True, **run(spec)}
    except (InstallError, KeyError, ValueError, OSError, tarfile.TarError) as exc:
        result = {"ok": False, "error": str(exc)[:500]}
    sys.stdout.write(RESULT_PREFIX + json.dumps(result) + "\n")
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()

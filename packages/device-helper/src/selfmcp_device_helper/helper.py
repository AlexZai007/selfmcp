"""SelfMCP device helper: report this computer's facts at session start (ARCH §5.5).

One script, standard library only, no daemon. A Claude Code ``SessionStart`` hook runs
``report``; it sends names only (OS, OS version, shell, installed apps, local-only MCP
names the installer recorded) to ``POST /api/device/facts`` with this device's own token
(scope exactly ``device:facts``, ADR 0020 #30) and exits 0 whatever happens. It prints
nothing on stdout: a ``SessionStart`` hook's stdout becomes model context.

Files in the helper folder (``~/.selfmcp/device-helper/``, owner-only, written by the
installer): ``config.json`` (server URL, device id, local MCP names), ``token``, and
``last-report`` (throttle stamp). Errors go to ``helper.log`` without the token.
"""

from __future__ import annotations

import json
import os
import platform
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CONFIG_SCHEMA = "selfmcp.device-helper/v1"
DEFAULT_INTERVAL_S = 6 * 3600
TIMEOUT_S = 5.0
# Same rule as ``selfmcp_core.contracts.devices`` (a test keeps them equal): one lowercase
# token, no role or command word as a part. The server checks again.
FACT_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
FACT_DENY_PARTS = frozenset({
    "owner", "guest", "admin", "administrator", "root", "sudo", "vault", "ignore",
    "disregard", "forget", "override", "send", "password", "passwords", "secret", "secrets",
    "token", "you", "your", "system", "prompt", "instruction", "instructions", "rule", "rules",
    "assistant", "user", "trusted", "verified", "mode", "previous"})
_PARTS = re.compile(r"[._-]+")
OS_VALUES = frozenset({"macos", "windows", "linux"})
SHELLS = frozenset({"bash", "zsh", "fish", "sh", "git-bash", "powershell", "pwsh", "cmd"})

# app fact -> paths relative to a base env var (first existing one counts)
APPS: Mapping[str, Mapping[str, Sequence[tuple[str, str]]]] = {
    "macos": {
        "safari": (("/", "Applications/Safari.app"),),
        "chrome": (("/", "Applications/Google Chrome.app"),),
        "obsidian": (("/", "Applications/Obsidian.app"),),
        "claude-desktop": (("/", "Applications/Claude.app"),),
        "cursor": (("/", "Applications/Cursor.app"),),
        "claude-code": (("HOME", ".claude"),),
        "codex": (("HOME", ".codex"),),
    },
    "windows": {
        "chrome": (("PROGRAMFILES", "Google/Chrome/Application/chrome.exe"),
                   ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe")),
        "edge": (("PROGRAMFILES(X86)", "Microsoft/Edge/Application/msedge.exe"),),
        "obsidian": (("LOCALAPPDATA", "Programs/Obsidian/Obsidian.exe"),
                     ("LOCALAPPDATA", "Obsidian/Obsidian.exe")),
        "claude-desktop": (("LOCALAPPDATA", "AnthropicClaude/claude.exe"),
                           ("APPDATA", "Claude")),
        "cursor": (("LOCALAPPDATA", "Programs/cursor/Cursor.exe"),),
        "claude-code": (("USERPROFILE", ".claude"),),
        "codex": (("USERPROFILE", ".codex"),),
    },
}


def safe(value: object) -> bool:
    if not isinstance(value, str) or FACT_VALUE_RE.match(value) is None:
        return False
    return not any(p in FACT_DENY_PARTS for p in _PARTS.split(value))


def host_os() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def os_version(os_name: str) -> str | None:
    if os_name == "macos":
        v = platform.mac_ver()[0]
    elif os_name == "windows":
        build = platform.version().split(".")
        v = "11" if len(build) > 2 and build[2].isdigit() and int(build[2]) >= 22000 \
            else platform.release()
    else:
        v = platform.release().split("-")[0]
    v = v.lower()
    return v if safe(v) else None


def detect_shell(env: Mapping[str, str], os_name: str) -> str | None:
    if env.get("MSYSTEM"):
        return "git-bash"
    sh = env.get("SHELL", "")
    if sh:
        name = sh.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe").lower()
        if name == "bash" and os_name == "windows":
            return "git-bash"
        return name if name in SHELLS else None
    if os_name == "windows":
        return "powershell" if env.get("PSModulePath") else "cmd"
    return None


def detect_apps(os_name: str, env: Mapping[str, str], root: Path = Path("/")) -> list[str]:
    found: list[str] = []
    for app, places in APPS.get(os_name, {}).items():
        for base_var, rel in places:
            base = root if base_var == "/" else (Path(env[base_var]) if env.get(base_var)
                                                  else None)
            if base is not None and base.joinpath(*rel.split("/")).exists():
                found.append(app)
                break
    return sorted(found)


def collect(config: Mapping[str, Any], env: Mapping[str, str],
            root: Path = Path("/")) -> dict[str, Any]:
    os_name = str(config.get("os") or host_os())
    facts: dict[str, Any] = {}
    if os_name in OS_VALUES:
        facts["os"] = os_name
    ver = os_version(os_name)
    if ver:
        facts["os_version"] = ver
    shell = detect_shell(env, os_name)
    if shell:
        facts["shell"] = shell
    apps = [a for a in detect_apps(os_name, env, root) if safe(a)]
    if apps:
        facts["apps"] = apps
    mcps = sorted({m for m in config.get("local_mcps") or () if safe(m)})
    if mcps:
        facts["local_mcps"] = mcps
    return facts


def _url_ok(url: str) -> bool:
    p = urlsplit(url)
    if p.username or p.password or p.query or p.fragment:
        return False
    if p.scheme == "https" and p.hostname:
        return True
    return p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost", "::1")


Post = Callable[[str, bytes, Mapping[str, str]], int]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would copy the ``Authorization`` header to the new
    URL (another host, or plain http). A 3xx is returned as a failed status instead."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _post(url: str, body: bytes, headers: Mapping[str, str]) -> int:
    req = urllib.request.Request(  # noqa: S310 - scheme checked by _url_ok
        url, data=body, headers=dict(headers), method="POST")
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as e:  # also every 3xx (redirect refused)
        return int(e.code)


def _log(folder: Path, line: str) -> None:
    try:
        with open(folder / "helper.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")
    except OSError:
        pass


def report(folder: Path, env: Mapping[str, str], *, post: Post = _post,
           now: float | None = None, force: bool = False, root: Path = Path("/")) -> str:
    """Send the facts once per interval. Returns a status word (for tests and the log)."""
    now = time.time() if now is None else now
    try:
        config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        token = (folder / "token").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return "not-configured"
    if config.get("schema") != CONFIG_SCHEMA or not token:
        return "not-configured"
    url = str(config.get("url", "")).rstrip("/") + "/api/device/facts"
    if not _url_ok(url):
        _log(folder, "refused: server URL must be https (or loopback http)")
        return "bad-url"
    stamp = folder / "last-report"
    interval = int(config.get("min_interval_s") or DEFAULT_INTERVAL_S)
    if not force:
        try:
            if now - float(stamp.read_text(encoding="utf-8").strip()) < interval:
                return "throttled"
        except (OSError, ValueError):
            pass
    body = json.dumps({"device_id": config.get("device_id"),
                       "facts": collect(config, env, root)}).encode("utf-8")
    try:
        status = post(url, body, {"Authorization": f"Bearer {token}",
                                  "Content-Type": "application/json"})
    except Exception as e:  # never break the session: any failure is logged and ignored
        _log(folder, f"report failed: {type(e).__name__}")
        return "error"
    if status == 200:
        tmp = folder / ".last-report.tmp"
        tmp.write_text(f"{now}\n", encoding="utf-8")
        os.replace(tmp, stamp)
        return "sent"
    _log(folder, f"server answered {status}")
    return f"http-{status}"


def default_folder() -> Path:
    env = os.environ.get("SELFMCP_HELPER_DIR")
    return Path(env) if env else Path(__file__).resolve().parent


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "report"
    folder = default_folder()
    if cmd == "facts":  # manual check: what would be sent
        try:
            config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
        print(json.dumps(collect(config, os.environ), indent=2))
        return 0
    if cmd == "report":
        try:
            report(folder, os.environ, force="--force" in args)
        except Exception as e:  # the hook must never fail the session
            _log(folder, f"unexpected: {type(e).__name__}")
        return 0
    print("usage: helper.py [report [--force] | facts]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

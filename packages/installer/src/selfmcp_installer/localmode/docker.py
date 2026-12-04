"""Docker Desktop preflight for ``start --local`` (ARCH §1.3, PLAN M5 "Local mode").

macOS: Docker Desktop installed and its engine running. Windows 11: WSL 2 set up, Docker
Desktop running with the WSL 2 engine in Linux-containers mode. Both: Compose v2, enough
memory for the stack, enough free disk. Every failure is a ``NeedsUser`` with one plain
instruction; nothing is installed or changed here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from selfmcp_installer.contracts.phase import NeedsUser

if TYPE_CHECKING:
    from selfmcp_installer.daemon import Host

MIN_MEMORY = 1_800_000_000  # same floor as a VPS (ARCH §13.4)
MIN_DISK = 5 * 1024**3
DOCKER_URL = "https://docs.docker.com/desktop/"


@dataclass(frozen=True)
class DockerFacts:
    docker: str
    server_version: str
    memory: int
    desktop: bool
    compose_version: str
    warnings: tuple[str, ...] = ()


def _install_hint(host: Host) -> str:
    if host.kind == "windows":
        return (f"install Docker Desktop for Windows ({DOCKER_URL}), choose the WSL 2 "
                "engine, start it, then press Retry")
    return (f"install Docker Desktop for Mac ({DOCKER_URL}), start it once, then press "
            "Retry")


WSL1_HINT = ("WSL uses version 1 by default. In PowerShell run: wsl --set-default-version "
             "2, then press Retry")


def wsl_versions(text: str) -> dict[str, str]:
    """``wsl -l -v`` rows as {name: version}; the default row is also under ``*``. Only
    the layout is read (``*`` marker, name first, version last), never the localized
    header, so it works in any Windows language."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[-1].isdigit():
            continue
        default = parts[0] == "*"
        if default:
            parts = parts[1:]
        if len(parts) >= 3:
            out[parts[0].lower()] = parts[-1]
            if default:
                out["*"] = parts[-1]
    return out


def wsl_check(host: Host) -> list[str]:
    """Windows only: WSL is installed, Docker Desktop's distro and the default distro use
    version 2. Returns warnings (the version could not be read)."""
    got = host.runner(["wsl", "--status"], timeout=30)
    if got.returncode != 0:
        raise NeedsUser("Windows Subsystem for Linux (WSL 2) is not set up. Open "
                        "PowerShell as administrator, run: wsl --install, restart "
                        "Windows, then press Retry")
    english = re.search(r"Default Version:\s*(\d)", got.text())
    if english and english.group(1) != "2":
        raise NeedsUser(WSL1_HINT)
    listed = host.runner(["wsl", "--list", "--verbose"], timeout=30)
    rows = wsl_versions(listed.text()) if listed.returncode == 0 else {}
    if rows.get("docker-desktop", "2") != "2":
        raise NeedsUser("Docker Desktop's WSL distribution runs on WSL 1. In PowerShell "
                        "run: wsl --set-version docker-desktop 2, then press Retry")
    if rows.get("*", "2") != "2":
        raise NeedsUser(WSL1_HINT)
    if not english and not rows:
        return ["could not read the WSL version; Local mode needs WSL 2 (wsl "
                "--set-default-version 2)"]
    return []


def docker_preflight(host: Host, data_dir: Path) -> DockerFacts:
    docker = host.which("docker")
    if not docker:
        raise NeedsUser("Docker Desktop is not installed: " + _install_hint(host))
    warnings: list[str] = wsl_check(host) if host.kind == "windows" else []
    info = host.runner([docker, "info", "--format", "{{json .}}"], timeout=60)
    if info.returncode != 0:
        raise NeedsUser("Docker Desktop is not running. Start it, wait until it shows "
                        "\"Engine running\", then press Retry")
    try:
        data = json.loads(info.text())
    except ValueError:
        raise NeedsUser("Docker did not answer as expected; restart Docker Desktop, then "
                        "press Retry") from None
    if str(data.get("OSType", "linux")).lower() != "linux":
        raise NeedsUser("Docker Desktop is in Windows-containers mode. Right-click its "
                        "icon, choose \"Switch to Linux containers\", then press Retry")
    os_label = str(data.get("OperatingSystem", ""))
    desktop = "docker desktop" in os_label.lower()
    if host.kind in ("macos", "windows") and not desktop:
        warnings.append(f"Docker here is \"{os_label or 'unknown'}\", not Docker Desktop; "
                        "Local mode is tested with Docker Desktop")
    if host.kind == "windows" and desktop and "wsl" not in str(
            data.get("KernelVersion", "")).lower():
        warnings.append("Docker Desktop does not report the WSL 2 engine; Settings → "
                        "General → \"Use the WSL 2 based engine\" is recommended")
    memory = int(data.get("MemTotal") or 0)
    if memory and memory < MIN_MEMORY:
        gb = memory / 1024**3
        raise NeedsUser(f"Docker Desktop may use only {gb:.1f} GB of memory. In Docker "
                        "Desktop open Settings → Resources and set Memory to at least "
                        "2 GB, then press Retry")
    comp = host.runner([docker, "compose", "version", "--short"], timeout=30)
    if comp.returncode != 0:
        raise NeedsUser("Docker Compose v2 is missing. Update Docker Desktop, then press "
                        "Retry")
    free = host.disk_free(data_dir)
    if free < MIN_DISK:
        raise NeedsUser(f"only {free / 1024**3:.1f} GB of disk space is free; free at least "
                        "5 GB, then press Retry")
    return DockerFacts(docker=docker, server_version=str(data.get("ServerVersion", "")),
                       memory=memory, desktop=desktop,
                       compose_version=comp.text().strip(), warnings=tuple(warnings))

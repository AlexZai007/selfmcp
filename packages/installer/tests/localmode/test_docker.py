"""Docker Desktop preflight on macOS and Windows 11 (WSL 2), with a fake command runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from wizard_fakes import FakeRunner, mac_host, windows_host

from selfmcp_installer.contracts.phase import NeedsUser
from selfmcp_installer.daemon import Completed, Host
from selfmcp_installer.localmode.docker import docker_preflight

pytestmark = pytest.mark.m5
GB = 1024**3


def info(**over: Any) -> Completed:
    data = {"OSType": "linux", "OperatingSystem": "Docker Desktop", "MemTotal": 8 * GB,
            "ServerVersion": "28.3.0", "KernelVersion": "6.10.14-linuxkit"}
    data.update(over)
    return Completed(0, json.dumps(data).encode())


def runner(over: dict[tuple[str, ...], Any] | None = None) -> FakeRunner:
    table: dict[tuple[str, ...], Any] = {
        ("docker", "info"): info(),
        ("docker", "compose", "version"): Completed(0, b"2.39.1\n"),
        ("wsl", "--status"): Completed(0, "Default Version: 2\r\n".encode("utf-16-le")),
    }
    table.update(over or {})
    return FakeRunner(table)


def host(kind: str, tmp_path: Path, r: FakeRunner, *, docker: bool = True,
         free: int = 100 * GB) -> Host:
    make = windows_host if kind == "windows" else mac_host
    h = make(tmp_path, r, which=lambda n: "docker" if docker and n == "docker" else None)

    class H(type(h)):  # type: ignore[misc]
        def disk_free(self, path: Path) -> int:
            return free

    return H(**{f: getattr(h, f) for f in ("kind", "env", "runner", "which", "python")})


@pytest.mark.parametrize("kind", ["macos", "windows"])
def test_happy_path(tmp_path: Path, kind: str) -> None:
    r = runner({("docker", "info"): info(KernelVersion="5.15.167.4-microsoft-standard-WSL2")}
                  if kind == "windows" else {})
    facts = docker_preflight(host(kind, tmp_path, r), tmp_path)
    assert facts.desktop and facts.compose_version == "2.39.1" and not facts.warnings
    assert (["wsl", "--status"] in r.argvs()) == (kind == "windows")


@pytest.mark.parametrize(("kind", "hint"), [("macos", "Docker Desktop for Mac"),
                                            ("windows", "WSL 2 engine")])
def test_not_installed(tmp_path: Path, kind: str, hint: str) -> None:
    with pytest.raises(NeedsUser, match=hint):
        docker_preflight(host(kind, tmp_path, runner(), docker=False), tmp_path)


def test_not_running(tmp_path: Path) -> None:
    r = runner({("docker", "info"): Completed(1, b"", b"Cannot connect")})
    with pytest.raises(NeedsUser, match="not running"):
        docker_preflight(host("macos", tmp_path, r), tmp_path)


def test_wsl_missing(tmp_path: Path) -> None:
    r = runner({("wsl", "--status"): Completed(1, b"")})
    with pytest.raises(NeedsUser, match="wsl --install"):
        docker_preflight(host("windows", tmp_path, r), tmp_path)


def test_wsl_version_1(tmp_path: Path) -> None:
    r = runner({("wsl", "--status"): Completed(0, "Default Version: 1".encode("utf-16-le"))})
    with pytest.raises(NeedsUser, match="set-default-version 2"):
        docker_preflight(host("windows", tmp_path, r), tmp_path)


def test_windows_containers_mode(tmp_path: Path) -> None:
    r = runner({("docker", "info"): info(OSType="windows")})
    with pytest.raises(NeedsUser, match="Linux containers"):
        docker_preflight(host("windows", tmp_path, r), tmp_path)


def test_windows_without_wsl_engine_warns(tmp_path: Path) -> None:
    facts = docker_preflight(host("windows", tmp_path, runner()), tmp_path)
    assert any("WSL 2" in w for w in facts.warnings)


def test_low_memory(tmp_path: Path) -> None:
    r = runner({("docker", "info"): info(MemTotal=1 * GB)})
    with pytest.raises(NeedsUser, match="at least 2 GB"):
        docker_preflight(host("macos", tmp_path, r), tmp_path)


def test_compose_missing(tmp_path: Path) -> None:
    r = runner({("docker", "compose", "version"): Completed(1, b"")})
    with pytest.raises(NeedsUser, match="Compose v2"):
        docker_preflight(host("macos", tmp_path, r), tmp_path)


def test_low_disk(tmp_path: Path) -> None:
    with pytest.raises(NeedsUser, match="5 GB"):
        docker_preflight(host("macos", tmp_path, runner(), free=GB), tmp_path)


def test_not_docker_desktop_warns(tmp_path: Path) -> None:
    r = runner({("docker", "info"): info(OperatingSystem="Ubuntu 24.04")})
    facts = docker_preflight(host("macos", tmp_path, r), tmp_path)
    assert not facts.desktop and "not Docker Desktop" in facts.warnings[0]


def test_garbage_info(tmp_path: Path) -> None:
    r = runner({("docker", "info"): Completed(0, b"not json")})
    with pytest.raises(NeedsUser, match="restart Docker Desktop"):
        docker_preflight(host("macos", tmp_path, r), tmp_path)


GERMAN_LIST = ("  NAME              STATUS          VERSION\r\n"
               "* Ubuntu            Wird ausgeführt 2\r\n"
               "  docker-desktop    Beendet         1\r\n")


def test_wsl_version_read_without_english_text(tmp_path: Path) -> None:
    """A German Windows: no "Default Version:" line; ``wsl -l -v`` rows still parse."""
    german = runner({("wsl", "--status"): Completed(0, "Standardversion: 2".encode(
        "utf-16-le")), ("wsl", "--list", "--verbose"): Completed(0, GERMAN_LIST.encode(
            "utf-16-le"))})
    with pytest.raises(NeedsUser, match="docker-desktop 2"):
        docker_preflight(host("windows", tmp_path, german), tmp_path)
    default1 = runner({("wsl", "--status"): Completed(0, b"Standardversion: 1"),
                       ("wsl", "--list", "--verbose"): Completed(
                           0, "* Ubuntu  Beendet  1\n".encode("utf-16-le"))})
    with pytest.raises(NeedsUser, match="set-default-version 2"):
        docker_preflight(host("windows", tmp_path, default1), tmp_path)
    ok = runner({("wsl", "--status"): Completed(0, b"Standardversion: 2"),
                 ("wsl", "--list", "--verbose"): Completed(0, GERMAN_LIST.replace(
                     "Beendet         1", "Beendet         2").encode("utf-16-le"))})
    facts = docker_preflight(host("windows", tmp_path, ok), tmp_path)
    assert not any("WSL version" in w for w in facts.warnings)


def test_unreadable_wsl_version_warns(tmp_path: Path) -> None:
    r = runner({("wsl", "--status"): Completed(0, b"?"),
                ("wsl", "--list", "--verbose"): Completed(1, b"")})
    facts = docker_preflight(host("windows", tmp_path, r), tmp_path)
    assert any("could not read the WSL version" in w for w in facts.warnings)

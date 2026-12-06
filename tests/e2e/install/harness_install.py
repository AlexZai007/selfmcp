"""Bed for ``make e2e-install`` (ADR 0064): see ``compose.yaml`` next to this file.

    uv run python tests/e2e/install/harness_install.py up|stop|config

State (root password, installer home with the SSH key and known_hosts, CA roots, image
archives) lives in ``build/e2e-install/`` (git-ignored). Nothing here is a real secret:
the root password is random per bed.

Docker volumes are never removed. ``up`` recreates the bed container (fresh root file
system: sshd with password login, no Docker, no users) and then empties the bed's inner
Docker directories in place, so the inner stack starts from nothing as on a new server.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
# A second bed next to the default one: its own project, state folder, /24 and ports.
PROJECT = os.environ.get("E2E_INSTALL_PROJECT", "selfmcp-e2einstall")
STATE = ROOT / "build" / ("e2e-install" if PROJECT == "selfmcp-e2einstall"
                          else f"e2e-install-{PROJECT}")
NETWORK = f"{PROJECT}_acme"
NET = os.environ.get("E2E_INSTALL_NET", "10.231.0")
BED_IP = f"{NET}.10"
PEBBLE_IP = f"{NET}.20"
SSLIP = BED_IP.replace(".", "-") + ".sslip.io"
DOMAIN = "hub.selfmcp.test"  # the "own domain" scenario (fake DNS answers it)
SSH_PORT = int(os.environ.get("E2E_INSTALL_SSH_PORT", "2232"))
HTTP_PORT = int(os.environ.get("E2E_INSTALL_HTTP_PORT", "8098"))
HTTPS_PORT = int(os.environ.get("E2E_INSTALL_HTTPS_PORT", "8453"))
APP_IMAGE = os.environ.get("SELFMCP_APP_IMAGE", "selfmcp-app:e2einstall")
VAULTD_IMAGE = os.environ.get("SELFMCP_VAULTD_IMAGE", "selfmcp-vaultd:dev")
PROBE_IMAGE = "selfmcp-fakevps:dev"  # has curl; joins the bed network for HTTPS checks
PROD_CA, STAGING_CA = "https://pebble:14000/dir", "https://pebble:14001/dir"


def _compose(*args: str, check: bool = True, capture: bool = False
             ) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, FAKEVPS_ROOT_PASSWORD=root_password(), E2E_INSTALL_NET=NET,
               E2E_INSTALL_SSH_PORT=str(SSH_PORT), E2E_INSTALL_HTTP_PORT=str(HTTP_PORT),
               E2E_INSTALL_HTTPS_PORT=str(HTTPS_PORT))
    return subprocess.run(["docker", "compose", "-p", PROJECT, "-f", str(HERE / "compose.yaml"),
                           *args], check=check, env=env, text=True, capture_output=capture)


def _docker(*args: str, check: bool = True) -> str:
    return subprocess.run(["docker", *args], check=check, text=True,
                          capture_output=True).stdout


def bed_id() -> str:
    return _compose("ps", "-q", "fakevps", capture=True).stdout.strip()


def bed_exec(command: str, *, check: bool = True) -> str:
    return _docker("exec", bed_id(), "sh", "-c", command, check=check)


def root_password() -> str:
    path = STATE / "root-password"
    if not path.exists():
        from selfmcp_installer.ssh.keys import write_private

        STATE.mkdir(parents=True, exist_ok=True)
        write_private(path, secrets.token_urlsafe(18).encode())
    return path.read_text("utf-8").strip()


def run_dir() -> Path:
    """This bed's installer home (key, known_hosts): new per ``up``, since the bed's host
    key is new too. Older run folders stay; they are a few hundred bytes each."""
    marker = STATE / "current-run"
    if not marker.exists():
        new_run()
    return STATE / "runs" / marker.read_text().strip()


def new_run() -> Path:
    run = time.strftime("%Y%m%d-%H%M%S")
    (STATE / "runs" / run).mkdir(parents=True, exist_ok=True)
    (STATE / "current-run").write_text(run)
    return STATE / "runs" / run


def _wait_banner(port: int, budget: float = 120) -> None:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
                s.settimeout(3)
                if s.recv(64).startswith(b"SSH-"):
                    return
        except OSError:
            pass
        time.sleep(1)
    raise TimeoutError(f"no SSH banner on 127.0.0.1:{port}")


def up() -> Path:
    # Build the bed image only when it is missing (it is the M1 tests/fake_vps image);
    # `--build` would ask the registry about the base image on every run.
    if subprocess.run(["docker", "image", "inspect", PROBE_IMAGE], capture_output=True,
                      check=False).returncode != 0:
        _compose("build", "fakevps")
    _compose("up", "-d", "--force-recreate", "--wait")
    # A recreated bed keeps its inner Docker volumes; empty them in place (no Docker
    # daemon runs yet on the fresh root file system).
    bed_exec("find /var/lib/docker /var/lib/containerd -mindepth 1 -maxdepth 1 "
             "-exec rm -rf {} +")
    _wait_banner(SSH_PORT)
    return new_run()


def stop() -> None:
    """Stop the bed (containers removed, volumes kept)."""
    _compose("down", "--remove-orphans", check=False)


def minica() -> Path:
    out = STATE / "pebble-minica.pem"
    _compose("cp", "pebble:/test/certs/pebble.minica.pem", str(out))
    return out


def issuing_root(port: int) -> Path:
    """The root pebble signs certificates with (new on every pebble start)."""
    pem = bed_exec(f"curl -fsSk https://pebble:{port}/roots/0")
    assert "BEGIN CERTIFICATE" in pem, pem[-300:]
    out = STATE / f"pebble-root-{port}.pem"
    out.write_text(pem)
    return out


def image_archive(ref: str, name: str) -> Path:
    image_id = _docker("image", "inspect", "-f", "{{.Id}}", ref).strip().split(":")[-1]
    target = STATE / "images" / f"{name}-{image_id[:16]}.tar"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        _docker("save", "-o", str(tmp), ref)
        tmp.rename(target)
    return target


def provision_extra(*, local_images: bool = True, **overrides: Any) -> dict[str, Any]:
    """``FlowContext.extra["provision"]``: the fake VPS knobs (all test-only, env=fakevps).
    ``local_images=False``: no app/vaultd archives (the images come from a release)."""
    ca = minica()
    data: dict[str, Any] = {
        "env": "fakevps",
        "public_ip": BED_IP,
        "acme_staging_ca": STAGING_CA, "acme_staging_root": ca,
        "acme_ca": PROD_CA, "acme_root": ca,
        "tls_verify_root": issuing_root(15000),
        "extra_hosts": {"pebble": PEBBLE_IP},
        "dns_overrides": {SSLIP: BED_IP},
        "probe_port_map": {80: HTTP_PORT, 443: HTTPS_PORT},
        "healthz_timeout": 240,
        "tls_timeout": 150,
    }
    if local_images:
        data["images"] = {
            "app": {"ref": APP_IMAGE, "archive": image_archive(APP_IMAGE, "app")},
            "vaultd": {"ref": VAULTD_IMAGE, "archive": image_archive(VAULTD_IMAGE, "vaultd")}}
    data.update(overrides)
    return data


def https_status(url: str, root: Path, *, resolve_to: str = BED_IP) -> tuple[int, str]:
    """``curl`` from a container on the bed network, trusting only ``root``."""
    host = url.split("//", 1)[1].split("/", 1)[0].strip("[]")
    argv = ["docker", "run", "--rm", "--network", NETWORK, "-v", f"{root}:/root.pem:ro",
            "--entrypoint", "curl"]
    if host != resolve_to:
        argv += ["--add-host", f"{host}:{resolve_to}"]
    argv += [PROBE_IMAGE, "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "15",
             "--cacert", "/root.pem", url]
    res = subprocess.run(argv, text=True, capture_output=True, check=False, timeout=120)
    code = int(res.stdout.strip() or 0) if res.stdout.strip().isdigit() else 0
    return code, res.stderr.strip()


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "up":
        print(up())
    elif cmd == "stop":
        stop()
    elif cmd == "config":
        print(json.dumps(provision_extra(), indent=2, default=str))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

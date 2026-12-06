"""``make e2e-install-here``: install on the server itself (``start --here``, ADR 0107).

A fresh fake VPS (root password login, nothing installed) plays the server; the
installer runs INSIDE it, installed the README way (uv from astral.sh) from this
checkout:

1. The real CLI, non-interactive: ``selfmcp-install start --here --owner-key ...`` checks
   the machine, adds the owner's key, starts the daemon and prints the SSH tunnel command
   and the one-time window link. A ``curl`` of that link (the owner's browser through the
   tunnel) lets the daemon go on: phase 3 logs in to the server's own sshd on 127.0.0.1
   with no password and no question. ``--release-feed ''`` without images makes phase
   4 stop before it touches the server (no release to install), so this part changes
   nothing but the owner's key and the admin user; the daemon is stopped there.
2. Phases 1, 3, 4 with the fake-VPS knobs (``here_inside.py``): the whole provisioning
   from the signed release over 127.0.0.1, hardening proven against the live sshd.
3. From outside: password SSH is refused, the owner's key logs in as root, HTTPS answers.

Needs Docker (privileged containers), the internet (astral.sh, PyPI, the registry) and
SELFMCP_E2E_INSTALL_HERE=1 (set by the make target). Own bed project
(``selfmcp-e2ehere``), removed with its volumes by ``make e2e-install-here-down``.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m6,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_INSTALL_HERE") != "1",
                       reason="set by `make e2e-install-here` (needs Docker, internet)"),
]

sys.path.insert(0, str(Path(__file__).resolve().parent))
SRC = "/opt/src"
UV = "/root/.local/bin/uv"
INSTALL = f"cd {SRC} && {UV} run -q --package selfmcp-installer selfmcp-install"
MAX_FILE = 1_000_000  # the source copy leaves out the README videos and pictures


def sh(h: Any, command: str, *, check: bool = True, timeout: float = 900) -> str:
    res = subprocess.run(["docker", "exec", "-e", "HOME=/root", h.bed_id(), "sh", "-c",
                          command], text=True, capture_output=True, timeout=timeout,
                         check=False)
    if check and res.returncode != 0:
        raise AssertionError(f"{command!r} failed ({res.returncode}):\n{res.stdout[-2000:]}"
                             f"\n{res.stderr[-3000:]}")
    return res.stdout


def copy_source(h: Any) -> None:
    files = subprocess.run(["git", "ls-files", "-z", "--cached", "--others",
                            "--exclude-standard"], cwd=h.ROOT, check=True,
                           capture_output=True).stdout.decode().split("\0")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in files:
            p = h.ROOT / name
            if name and p.is_file() and p.stat().st_size <= MAX_FILE:
                tar.add(p, arcname=name)
    out = h.STATE / "here-src.tar"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(buf.getvalue())
    sh(h, f"mkdir -p {SRC}")
    subprocess.run(["docker", "cp", str(out), f"{h.bed_id()}:/opt/src.tar"], check=True)
    sh(h, f"tar -xf /opt/src.tar -C {SRC} && rm /opt/src.tar")


@pytest.fixture(scope="module")
def h() -> Any:
    import harness_install

    harness_install.up()
    copy_source(harness_install)
    # the README way: uv from astral.sh, then the installer from the source
    sh(harness_install, "curl -LsSf https://astral.sh/uv/install.sh | sh", timeout=300)
    sh(harness_install, f"cd {SRC} && {UV} sync -q --package selfmcp-installer",
       timeout=900)
    return harness_install


def feed() -> str:
    from selfmcp_installer.provision.release import DEFAULT_FEED

    return os.environ.get("SELFMCP_E2E_RELEASE_FEED") or DEFAULT_FEED


def owner_key(h: Any) -> Any:
    from selfmcp_installer.ssh import ensure_keypair

    return ensure_keypair(h.run_dir() / "owner_ed25519")


def state(h: Any) -> dict[str, Any]:
    return json.loads(sh(h, "cat /root/.selfmcp/install-state.json"))  # type: ignore[no-any-return]


@pytest.fixture(scope="module")
def cli_run(h: Any) -> dict[str, Any]:
    pub = owner_key(h).export_public_key("openssh").decode().strip()
    # sshd -T in the bed answers 22; the public IP is the bed's network address
    out = sh(h, f"{INSTALL} start --here --public-ip {h.BED_IP} --owner-key '{pub}' "
                "--release-feed ''", timeout=300)
    print(out)
    url = re.search(r"http://127\.0\.0\.1:(\d+)/\S+", out)
    assert url, out
    # the owner's browser through the tunnel: the one-time link sets the session cookie
    code = sh(h, f"curl -s -o /dev/null -w '%{{http_code}}' {url.group(0)}").strip()
    deadline = time.monotonic() + 600
    st: dict[str, Any] = {}
    while time.monotonic() < deadline:
        st = state(h)
        if st["phases"]["ssh"]["status"] in ("failed", "needs_user") or \
                st["phases"]["provision"]["status"] in ("failed", "needs_user", "done"):
            break
        time.sleep(3)
    status = sh(h, f"{INSTALL} status", check=False)
    pid = json.loads(sh(h, "cat /root/.selfmcp/daemon.json")).get("pid")
    sh(h, f"kill {pid} 2>/dev/null; true", check=False)
    return {"out": out, "code": code, "state": st, "status": status, "pub": pub,
            "port": url.group(1)}


def test_cli_start_here_prints_the_tunnel(cli_run: dict[str, Any], h: Any) -> None:
    out = cli_run["out"]
    assert out.splitlines()[0] == "RUNNING: preflight (1/13)"
    p = cli_run["port"]
    assert f"ssh -N -L {p}:127.0.0.1:{p} root@{h.BED_IP}" in out
    assert cli_run["code"] in ("302", "303", "307")


def test_cli_added_the_owner_key_and_logged_in_locally(cli_run: dict[str, Any],
                                                       h: Any) -> None:
    st = cli_run["state"]
    assert st["target"]["on_server"] is True and st["target"]["host"] == "127.0.0.1"
    assert st["target"]["public_ip"] == h.BED_IP
    ssh = st["phases"]["ssh"]
    assert ssh["status"] == "done", ssh
    assert ssh["detail"]["initial_login"] == "local"
    assert st["phases"]["wizard"]["status"] == "done"
    prov = st["phases"]["provision"]
    assert prov["status"] == "failed" and "lacks" in prov["message"], prov  # no release
    assert cli_run["pub"].split()[1] in sh(h, "cat /root/.ssh/authorized_keys")
    installer = sh(h, "cat /root/.ssh/selfmcp_ed25519.pub").split()[1]
    assert installer in sh(h, "cat /home/selfmcp/.ssh/authorized_keys")
    for pid in ("scan", "filter", "upload", "clients", "cleanup"):
        assert st["phases"][pid]["status"] in ("pending", "skipped")


@pytest.fixture(scope="module")
def provisioned(h: Any, cli_run: dict[str, Any]) -> dict[str, Any]:
    extra = h.provision_extra(local_images=False, release_feed=feed(),
                              release_channel="alpha", healthz_timeout=600,
                              tls_timeout=300)
    extra.pop("probe_port_map", None)  # no laptop: the fake VPS skips the port probe
    sh(h, "mkdir -p /opt/e2e")
    for key in ("acme_root", "acme_staging_root", "tls_verify_root"):
        src = Path(extra[key])
        subprocess.run(["docker", "cp", str(src), f"{h.bed_id()}:/opt/e2e/{src.name}"],
                       check=True)
        extra[key] = f"/opt/e2e/{src.name}"
    extra.update(run_dir="/root/here-run", bundle_dir=f"{SRC}/deploy", public_ip=h.BED_IP)
    payload = json.dumps(extra, default=str)
    subprocess.run(["docker", "exec", "-i", h.bed_id(), "sh", "-c",
                    "cat > /opt/e2e/settings.json"], input=payload, text=True, check=True)
    sh(h, f"cp {SRC}/tests/e2e/install/here_inside.py /opt/e2e/")
    out = sh(h, f"cd {SRC} && {UV} run -q --package selfmcp-installer python "
                "/opt/e2e/here_inside.py /opt/e2e/settings.json", timeout=1800)
    line = next(ln for ln in out.splitlines() if ln.startswith("RESULT "))
    result: dict[str, Any] = json.loads(line.removeprefix("RESULT "))
    print(json.dumps(result, indent=1))
    return result


def test_provisioned_from_the_server_itself(provisioned: dict[str, Any], h: Any) -> None:
    for pid in ("preflight", "ssh", "provision"):
        assert provisioned[pid]["status"] == "done", provisioned[pid]
    assert provisioned["asked"] == []  # no fingerprint, no password, nothing
    assert provisioned["url"] == f"https://{h.SSLIP}/mcp"
    assert provisioned["provision"]["detail"].get("password_auth_disabled") is True


def test_from_outside_password_off_owner_key_on_https_up(provisioned: dict[str, Any],
                                                         h: Any, cli_run: dict[str, Any]
                                                         ) -> None:
    from selfmcp_installer.ssh import KnownHosts, connect, offered_auth_methods

    known = KnownHosts(h.run_dir() / "outside_known_hosts")

    async def go() -> tuple[set[str], str]:
        async with await connect("127.0.0.1", h.SSH_PORT, "root", known_hosts=known,
                                 client_key=owner_key(h)) as s:
            who = (await s.run("id -un")).stdout.strip()
        methods = await offered_auth_methods("127.0.0.1", h.SSH_PORT, "root",
                                             known_hosts=known)
        return methods, who

    methods, who = asyncio.run(go())
    assert who == "root"
    assert "password" not in methods and "keyboard-interactive" not in methods
    code, err = h.https_status(f"https://{h.SSLIP}/healthz", h.issuing_root(15000))
    assert code == 200, err

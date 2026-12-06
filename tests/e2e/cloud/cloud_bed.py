"""The cloud e2e bed: a fake VPS of its own (tests/fake_vps image, project
``selfmcp-cloudvps``, 4 GB), Docker from Ubuntu's packages, the host firewall units, the
images, then ``deploy/cloud/host-install.sh`` exactly as on a server (TLS: Caddy's own CA,
on-demand; no owner stack to adopt). Everything is removed by ``down()``."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROJECT = "selfmcp-cloudvps"
CONTAINER = f"{PROJECT}-fakevps-1"
HTTPS_PORT = int(os.environ.get("CLOUD_E2E_HTTPS_PORT", "8463"))
DOMAIN = "cloud.test"
APP_IMAGE = os.environ.get("CLOUD_E2E_APP_IMAGE", "selfmcp-app:cloud-e2e")
IMAGES = {
    "SELFMCP_APP_IMAGE": APP_IMAGE,
    "SELFMCP_VAULTD_IMAGE": os.environ.get("CLOUD_E2E_VAULTD_IMAGE", "selfmcp-vaultd:dev"),
    "SELFMCP_RUNNER_PYTHON_IMAGE": os.environ.get("CLOUD_E2E_RUNNER_IMAGE",
                                                  "selfmcp-runner-python:dev"),
    "SELFMCP_EGRESS_PROXY_IMAGE": os.environ.get("CLOUD_E2E_EGRESS_IMAGE",
                                                 "selfmcp-egress-proxy:dev"),
    "SELFMCP_POSTGRES_IMAGE": "pgvector/pgvector:0.8.1-pg16",
}
CLOUD_IMAGE = os.environ.get("CLOUD_E2E_CLOUD_IMAGE", "selfmcp-cloud:e2e")
CADDY_IMAGE = os.environ.get("CLOUD_E2E_CADDY_IMAGE", "selfmcp-front-caddy:dev")

OVERRIDE = """\
services:
  fakevps:
    mem_limit: 4g
    memswap_limit: 4g
"""


def sh(cmd: list[str], *, check: bool = True, stdin: bytes | None = None,
       env: dict[str, str] | None = None, wait_s: float = 1800) -> str:
    res = subprocess.run(cmd, input=stdin, capture_output=True, timeout=wait_s, check=False,
                         env={**os.environ, **(env or {})})
    out = res.stdout.decode(errors="replace")
    if check and res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:6])}: {res.stderr.decode(errors='replace')[-800:]}"
                           f"\n{out[-400:]}")
    return out


def bed(cmd: str, *, check: bool = True, wait_s: float = 1800) -> str:
    """A shell command as root on the fake VPS."""
    return sh(["docker", "exec", CONTAINER, "bash", "-lc", cmd], check=check, wait_s=wait_s)


def compose(*args: str) -> list[str]:
    state = ROOT / "build" / "cloud-e2e"
    state.mkdir(parents=True, exist_ok=True)
    (state / "override.yaml").write_text(OVERRIDE)
    return ["docker", "compose", "-p", PROJECT, "-f", str(ROOT / "tests/fake_vps/compose.yaml"),
            "-f", str(state / "override.yaml"), *args]


def up() -> None:
    sh(compose("up", "-d", "--build", "fakevps"),
       env={"FAKEVPS_ROOT_PASSWORD": "unused-in-e2e", "FAKEVPS_SSH_PORT": "2262",
            "FAKEVPS_HTTP_PORT": "8099", "FAKEVPS_HTTPS_PORT": str(HTTPS_PORT)})
    for _ in range(60):
        if "running" in bed("systemctl is-system-running || true", check=False) or \
                "degraded" in bed("systemctl is-system-running || true", check=False):
            break
        time.sleep(2)


def down() -> None:
    sh(compose("down", "-v", "--remove-orphans"), check=False,
       env={"FAKEVPS_SSH_PORT": "2262", "FAKEVPS_HTTP_PORT": "8099",
            "FAKEVPS_HTTPS_PORT": str(HTTPS_PORT)})


def install_docker() -> None:
    if bed("command -v docker >/dev/null && docker compose version >/dev/null && echo yes",
           check=False).strip() == "yes":
        return
    bed("export DEBIAN_FRONTEND=noninteractive; apt-get update -q && "
        "apt-get install -y -q --no-install-recommends docker.io docker-compose-v2 iptables "
        "&& systemctl enable --now docker", wait_s=1200)
    for _ in range(30):
        if bed("docker info >/dev/null 2>&1 && echo ok", check=False).strip() == "ok":
            return
        time.sleep(2)
    raise RuntimeError("docker did not start in the bed")


def host_units() -> None:
    """The provisioner's host files (ADR 0029/0032): runner firewall + DOCKER-USER."""
    files = {
        "/usr/local/sbin/selfmcp-runner-fw-rules": ROOT / "deploy/docker-user.rules",
        "/usr/local/sbin/selfmcp-runner-fw": ROOT / "deploy/host/selfmcp-runner-fw.sh",
        "/usr/local/sbin/selfmcp-docker-user": ROOT / "deploy/host/selfmcp-docker-user.sh",
        "/etc/systemd/system/selfmcp-runner-fw.service":
            ROOT / "deploy/host/selfmcp-runner-fw.service",
        "/etc/systemd/system/selfmcp-docker-user.service":
            ROOT / "deploy/host/selfmcp-docker-user.service",
    }
    for dst, src in files.items():
        sh(["docker", "exec", "-i", CONTAINER, "sh", "-c", f"cat > {dst}"],
           stdin=src.read_bytes())
    bed("chmod 0755 /usr/local/sbin/selfmcp-* && systemctl daemon-reload && "
        "systemctl enable --now selfmcp-docker-user.service selfmcp-runner-fw.service")


def load_images() -> None:
    have = bed("docker images --format '{{.Repository}}:{{.Tag}}'", check=False).split()
    want = [*IMAGES.values(), CLOUD_IMAGE, CADDY_IMAGE]
    missing = [i for i in want if i not in have]
    for img in missing:
        if not sh(["docker", "image", "inspect", img], check=False):
            sh(["docker", "pull", img], wait_s=1200)
    if missing:
        data = subprocess.run(["docker", "save", *missing], capture_output=True, check=True,
                              timeout=1800).stdout
        sh(["docker", "exec", "-i", CONTAINER, "docker", "load"], stdin=data, wait_s=1800)


def bed_ip() -> str:
    return bed("hostname -I | awk '{print $1}'").strip()


def host_install() -> str:
    """Upload the bundle and run the host setup; returns its output (console link)."""
    files = {"compose.cloud.yaml": ROOT / "deploy/cloud/compose.cloud.yaml",
             "host-install.sh": ROOT / "deploy/cloud/host-install.sh",
             "docker-user.rules": ROOT / "deploy/docker-user.rules",
             "selfmcp-runner-fw.sh": ROOT / "deploy/host/selfmcp-runner-fw.sh"}
    bed("install -d -m 0750 /opt/selfmcp-cloud/bundle")
    for name, src in files.items():
        sh(["docker", "exec", "-i", CONTAINER, "sh", "-c",
            f"cat > /opt/selfmcp-cloud/bundle/{name}"], stdin=src.read_bytes())
    rel = " ".join(f"{k}={v}" for k, v in IMAGES.items())
    return bed(f"env CLOUD_DOMAINS={DOMAIN} CLOUD_TLS=internal CLOUD_PROBE_IP={bed_ip()} "
               f"ADOPT_DIR=/opt/none CLOUD_IMAGE={CLOUD_IMAGE} CLOUD_CADDY_IMAGE={CADDY_IMAGE} "
               f"RELEASE_IMAGES='{rel}' sh /opt/selfmcp-cloud/bundle/host-install.sh 2>&1",
               wait_s=900)


def app_exec(project: str, cmd: str, *, check: bool = True) -> str:
    return bed(f"docker exec {project}-app-1 {cmd}", check=check)


def static_token(project: str) -> str:
    out = app_exec(project, "selfmcp token create --label cloud-e2e --mode compact "
                            "--expires 1d --family other")
    tok = out.strip().splitlines()[-1].strip()
    assert tok and " " not in tok
    return tok

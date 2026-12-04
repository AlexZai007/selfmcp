"""Fake VPS test bed helpers, used by ``mk/fakevps.mk`` and ``tests/e2e``.

    uv run python tests/fake_vps/harness.py up|down|stats|config

State (root password, installer SSH key, known_hosts, image archives, artifacts) lives
in ``tests/fake_vps/.state/`` (git-ignored). Nothing here is a real secret: the root
password is random per bed and dies with ``down``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "tests" / "fake_vps"
# A second bed beside a running one: other project, state dir and FAKEVPS_*_PORT values.
STATE = Path(os.environ.get("FAKEVPS_STATE") or HERE / ".state")
PROJECT = os.environ.get("FAKEVPS_PROJECT", "selfmcp-fakevps")
NETWORK = f"{PROJECT}_acme"
SITE = "selfmcp.test"
SSH_PORT = int(os.environ.get("FAKEVPS_SSH_PORT", "2222"))
APP_IMAGE = os.environ.get("SELFMCP_APP_IMAGE", "selfmcp-app:dev")
TOKEN_RE = re.compile(r"\bsmcp_st_[A-Za-z0-9_\-]{16,}")
# The WS4 remote fixture runs next to the app (tests/fake_vps/overlay/compose.yaml).
FIXTURE_NS = "fixture"
FIXTURE = ROOT / "tests" / "fixtures" / "upstreams" / "remote_fixture" / "server.py"
FIXTURE_REMOTES = json.dumps([{
    "ns": FIXTURE_NS, "url": "http://remote-fixture:9100/mcp",
    "effects": {"read": ["echo", "add"]},
}], separators=(",", ":"))
# Connectors (ADR 0032): runner images, packed local sources, GreenMail.
RUNNER_DEV = "selfmcp-runner-python:dev"
RUNNER_E2E = "selfmcp-runner-python:e2e"   # + the GreenMail certificate as a trusted root
EGRESS_IMAGE = "selfmcp-egress-proxy:dev"
GREENMAIL_IMAGE = ("greenmail/standalone@sha256:"
                   "d6db42a4fc258fec0948b1ae7b579fd06947cc92087c162ec0597972a6c36850")
MAIL_HOSTS = ("imap.mail.example.org", "smtp.mail.example.org")
MAIL_NET, MAIL_SUBNET = "selfmcp-e2e-mail", "10.215.99.0/24"
# overlay name of the e2e manifest -> connector folder (source.path becomes the folder name)
CONNECTORS = {
    "fx-echo": ROOT / "connectors" / "_fixtures" / "echo-service",
    "fx-login": ROOT / "connectors" / "_fixtures" / "multi-step-login",
    "fx-burst": ROOT / "connectors" / "_fixtures" / "event-burst",
    "mail": ROOT / "connectors" / "mail",
}


def _compose(*args: str, check: bool = True, capture: bool = False,
             ) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, FAKEVPS_ROOT_PASSWORD=root_password())
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, "-f", str(HERE / "compose.yaml"), *args],
        check=check, env=env, text=True, capture_output=capture)


def _docker(*args: str, check: bool = True) -> str:
    return subprocess.run(["docker", *args], check=check, text=True,
                          capture_output=True).stdout


def root_password() -> str:
    path = STATE / "root-password"
    if not path.exists():
        from selfmcp_installer.ssh.keys import write_private

        STATE.mkdir(parents=True, exist_ok=True)
        write_private(path, secrets.token_urlsafe(18).encode())
    return path.read_text("utf-8").strip()


def _wait_tcp_banner(port: int, budget: float = 90) -> None:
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


def up() -> None:
    _compose("up", "-d", "--build", "--wait")
    _wait_tcp_banner(SSH_PORT)


def down() -> None:
    """Remove the bed: containers, its inner Docker volumes, SSH state (not image cache)."""
    if (HERE / "compose.yaml").exists():
        _compose("down", "-v", "--remove-orphans", check=False)
    for name in ("ssh", "root-password", "pebble-minica.pem"):
        p = STATE / name
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()


def pebble_minica() -> Path:
    out = STATE / "pebble-minica.pem"
    _compose("cp", "pebble:/test/certs/pebble.minica.pem", str(out))
    return out


def pebble_ip() -> str:
    cid = _compose("ps", "-q", "pebble", capture=True).stdout.strip()
    nets = json.loads(_docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", cid))
    return str(nets[NETWORK]["IPAddress"])


def app_archive(image: str = APP_IMAGE) -> Path:
    """``docker save`` of the local app image, cached by image id."""
    image_id = _docker("image", "inspect", "-f", "{{.Id}}", image).strip().split(":")[-1]
    target = STATE / "images" / f"app-{image_id[:16]}.tar"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        for old in target.parent.glob("app-*.tar"):
            old.unlink()
        tmp = target.with_suffix(".tmp")
        _docker("save", "-o", str(tmp), image)
        tmp.rename(target)
    return target


def image_archive(ref: str, name: str) -> Path:
    """``docker save`` of a local image, cached by image id."""
    image_id = _docker("image", "inspect", "-f", "{{.Id}}", ref).strip().split(":")[-1]
    target = STATE / "images" / f"{name}-{image_id[:16]}.tar"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        for old in target.parent.glob(f"{name}-*.tar"):
            old.unlink()
        tmp = target.with_suffix(".tmp")
        _docker("save", "-o", str(tmp), ref)
        tmp.rename(target)
    return target


def greenmail_certs() -> tuple[Path, Path]:
    """(PKCS12 keystore, PEM certificate) for the GreenMail host names, made once per bed
    state with the image's own keytool. Test-only, two-day validity."""
    certs = STATE / "greenmail"
    p12, pem = certs / "greenmail.p12", certs / "ca.pem"
    if p12.exists() and pem.exists():
        return p12, pem
    certs.mkdir(parents=True, exist_ok=True)
    os.chmod(certs, 0o777)
    kt = ["run", "--rm", "--user", "root", "--entrypoint", "keytool", "-v",
          f"{certs}:/certs", GREENMAIL_IMAGE]
    san = ",".join(f"dns:{h}" for h in MAIL_HOSTS)
    _docker(*kt, "-genkeypair", "-alias", "gm", "-keyalg", "RSA", "-keysize", "2048",
            "-validity", "2", "-dname", f"CN={MAIL_HOSTS[0]}", "-ext", f"SAN={san}",
            "-ext", "BC:c=ca:true", "-storetype", "PKCS12", "-keystore",
            "/certs/greenmail.p12", "-storepass", "changeit", "-keypass", "changeit")
    _docker(*kt, "-exportcert", "-rfc", "-alias", "gm", "-keystore", "/certs/greenmail.p12",
            "-storepass", "changeit", "-file", "/certs/ca.pem")
    _docker("run", "--rm", "--user", "root", "--entrypoint", "chmod", "-v",
            f"{certs}:/certs", GREENMAIL_IMAGE, "0644", "/certs/greenmail.p12",
            "/certs/ca.pem")
    return p12, pem


def runner_e2e_image() -> str:
    """The python runner image plus the GreenMail certificate as a trusted root (test-only;
    production runners trust the public CAs only)."""
    _, pem = greenmail_certs()
    ctx = STATE / "runner-e2e"
    ctx.mkdir(parents=True, exist_ok=True)
    shutil.copy(pem, ctx / "e2e-mail.crt")
    shutil.copy(HERE / "runner-e2e.Dockerfile", ctx / "Dockerfile")
    subprocess.run(["docker", "build", "-q", "--build-arg", f"BASE={RUNNER_DEV}", "-t",
                    RUNNER_E2E, str(ctx)], check=True, capture_output=True)
    return RUNNER_E2E


def packed_sources() -> dict[str, Path]:
    """Overlay files: ``<folder>.tar.gz`` (self-contained local source, cached by the
    content of the folder + SDK) and ``<name>.yaml`` (the manifest with ``source.path`` =
    the folder name, i.e. relative to SELFMCP_CONNECTORS_SOURCES_DIR=/opt/e2e)."""
    import hashlib

    import yaml

    sys.path.insert(0, str(ROOT / "tools"))
    from pack_connector import pack

    out: dict[str, Path] = {}
    src_dir = STATE / "sources"
    src_dir.mkdir(parents=True, exist_ok=True)
    sdk = ROOT / "packages" / "connector-sdk" / "src"
    for name, folder in CONNECTORS.items():
        h = hashlib.sha256()
        for root in (folder, sdk):
            for f in sorted(root.rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts and "tests" not in f.parts:
                    h.update(str(f.relative_to(root)).encode() + f.read_bytes())
        key = h.hexdigest()[:16]
        tgz = src_dir / f"{folder.name}-{key}.tar.gz"
        if not tgz.exists():
            for old in src_dir.glob(f"{folder.name}-*.tar.gz"):
                old.unlink()
            with tempfile.TemporaryDirectory() as tmp:
                built = pack(folder, Path(tmp))
                shutil.move(str(built), tgz)
        out[f"{folder.name}.tar.gz"] = tgz
        manifest = yaml.safe_load((folder / "selfmcp.connector.yaml").read_text())
        manifest["source"]["path"] = folder.name
        mpath = src_dir / f"{name}.yaml"
        mpath.write_text(yaml.safe_dump(manifest, sort_keys=False))
        out[f"{name}.yaml"] = mpath
    return out


def config(**overrides: Any) -> Any:
    from selfmcp_installer.provision import ProvisionConfig

    data: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": SSH_PORT,
        "user": "root",
        "password": root_password(),
        "key_path": STATE / "ssh" / "id_ed25519",
        "known_hosts_path": STATE / "ssh" / "known_hosts",
        "env": "fakevps",
        # M1 bed: fixed site name behind docker DNS, no vaultd overlay. The M5 defaults
        # (hostname chain, vaultd) run in `make e2e-install-provision` (ADR 0064).
        "hostname_chain": False,
        "vault": False,
        "site_address": SITE,
        "acme_ca": "https://pebble:14000/dir",
        "acme_root": pebble_minica(),
        "extra_hosts": {"pebble": pebble_ip()},
        "bundle_dir": ROOT / "deploy",
        "images": {"app": {"ref": APP_IMAGE, "archive": app_archive()},
                   "runner_python": {"ref": RUNNER_E2E,
                                     "archive": image_archive(runner_e2e_image(), "runner")},
                   "egress_proxy": {"ref": EGRESS_IMAGE,
                                    "archive": image_archive(EGRESS_IMAGE, "egress")}},
        "connectors": True,
        "overlay": {"compose.yaml": HERE / "overlay" / "compose.yaml",
                    "remote_fixture.py": FIXTURE,
                    "fixture_launch.py": HERE / "overlay" / "fixture_launch.py",
                    "greenmail.p12": greenmail_certs()[0],
                    **packed_sources()},
        "app_env": {"SELFMCP_GATEWAY_REMOTES": FIXTURE_REMOTES,
                    "SELFMCP_CONNECTORS_SOURCES_DIR": "/opt/e2e",
                    "SELFMCP_ORCH_EGRESS_EXTRA_NETWORKS": MAIL_NET,
                    "SELFMCP_ORCH_EGRESS_ALLOW_PRIVATE": MAIL_SUBNET},
        "healthz_timeout": 240,
    }
    data.update(overrides)
    return ProvisionConfig.model_validate(data)


async def admin_run(command: str) -> str:
    """Run a command on the bed as the admin user (after provisioning)."""
    from selfmcp_installer.ssh import KnownHosts, connect, ensure_keypair

    key = ensure_keypair(STATE / "ssh" / "id_ed25519")
    async with await connect("127.0.0.1", SSH_PORT, "selfmcp",
                             known_hosts=KnownHosts(STATE / "ssh" / "known_hosts"),
                             client_key=key) as s:
        return (await s.run(command, check=False)).stdout


def compose_on_bed(args: str) -> str:
    return asyncio.run(admin_run(f"cd /opt/selfmcp && docker compose {args}"))


def static_token() -> str | None:
    """Create a static token through the app CLI, if this app build has it (WS2)."""
    out = compose_on_bed("exec -T app selfmcp token create --label e2e --mode compact "
                         "--expires 1d 2>/dev/null")
    m = TOKEN_RE.search(out)
    return m.group(0) if m else None


def app_exec(command: str) -> str:
    """Run a shell command inside the app container on the bed (stdout only)."""
    return compose_on_bed(f"exec -T app sh -c {shlex.quote(command)}")


def run_probe(*, token: str | None = None, query_marker: str = "", note_path: str = "",
              get_once: str = "", extra_env: tuple[str, ...] = ()) -> dict[str, Any]:
    env = dict(os.environ)
    argv = ["docker", "run", "--rm", "--network", NETWORK,
            "-v", f"{ROOT / 'tests' / 'e2e' / 'probe.py'}:/probe/probe.py:ro",
            "-v", f"{STATE / 'pebble-minica.pem'}:/probe/minica.pem:ro",
            "--entrypoint", "python"]
    if token:
        env["PROBE_TOKEN"] = token
        argv += ["-e", "PROBE_TOKEN"]
    for name in extra_env:  # values stay in the environment, never on the command line
        argv += ["-e", name]
    argv += [APP_IMAGE, "/probe/probe.py", "--site", SITE, "--minica", "/probe/minica.pem"]
    if query_marker:
        argv += ["--query-marker", query_marker]
    if note_path:
        argv += ["--note-path", note_path, "--fixture-ns", FIXTURE_NS]
    if get_once:
        argv += ["--get-once", get_once]
    res = subprocess.run(argv, env=env, text=True, capture_output=True,
                         check=False, timeout=400)
    if res.returncode != 0:
        raise RuntimeError(f"probe failed: {res.stderr[-2000:]}")
    return dict(json.loads(res.stdout.strip().splitlines()[-1]))


def docker_stats() -> Path:
    """Snapshot of memory use (outer container + inner stack) for the CI artifact."""
    out = STATE / "artifacts" / "docker-stats.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    fmt = "table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.CPUPerc}}"
    outer = _docker("stats", "--no-stream", "--format", fmt,
                    f"{PROJECT}-fakevps-1", f"{PROJECT}-pebble-1", check=False)
    inner = asyncio.run(admin_run(f"docker stats --no-stream --format '{fmt}'; echo; free -m"))
    out.write_text(f"# outer (fake VPS capped at 2 GB)\n{outer}\n# inside the fake VPS\n{inner}",
                   "utf-8")
    return out


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "up":
        up()
    elif cmd == "down":
        down()
    elif cmd == "stats":
        print(docker_stats())
    elif cmd == "config":
        print(config().model_dump_json(indent=2, exclude={"password"}))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

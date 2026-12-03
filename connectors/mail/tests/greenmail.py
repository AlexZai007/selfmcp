"""A throwaway GreenMail server for mail tests (no real accounts, ARCH §17).

Starts ``greenmail/standalone`` pinned by digest with a fresh self-signed certificate for
``localhost``/``127.0.0.1`` (made with the image's own ``keytool``), so the connector's
normal, verified TLS path is tested. The image is not pulled unless
``SELFMCP_GREENMAIL_PULL=1``; without Docker or the image the tests skip, and with
``SELFMCP_REQUIRE_GREENMAIL=1`` they fail instead.
"""

from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

IMAGE = ("greenmail/standalone@sha256:"
         "d6db42a4fc258fec0948b1ae7b579fd06947cc92087c162ec0597972a6c36850")  # 2.1.3
STOREPASS = "changeit"
USERS = {"alice@example.test": "alice-pass", "bob@example.test": "bob-pass"}


class Unavailable(Exception):
    pass


@dataclass
class GreenMail:
    name: str
    imaps_port: int
    smtps_port: int
    smtp_port: int
    ca_file: Path

    def ssl_context(self) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=str(self.ca_file))

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)


def _docker(*args: str, check: bool = True, timeout: float = 120) -> str:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout,
                       check=False)
    if check and r.returncode != 0:
        raise Unavailable(f"docker {args[0]} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def _image_present() -> bool:
    r = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True,
                       check=False)
    return r.returncode == 0


def _port(name: str, container_port: int) -> int:
    out = _docker("port", name, f"{container_port}/tcp").strip().splitlines()[0]
    return int(out.rsplit(":", 1)[1])


def _wait_tls(port: int, ctx: ssl.SSLContext, deadline: float) -> None:
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as raw, \
                    ctx.wrap_socket(raw, server_hostname="localhost") as s:
                if s.recv(64):
                    return
        except OSError:
            time.sleep(0.5)
    raise Unavailable(f"GreenMail did not answer on {port}")


def start(workdir: Path) -> GreenMail:
    if shutil.which("docker") is None:
        raise Unavailable("docker is not installed")
    if subprocess.run(["docker", "info"], capture_output=True, check=False).returncode:
        raise Unavailable("docker is not running")
    if not _image_present():
        if os.environ.get("SELFMCP_GREENMAIL_PULL") != "1":
            raise Unavailable("GreenMail image not present (set SELFMCP_GREENMAIL_PULL=1)")
        _docker("pull", IMAGE, timeout=600)
    certs = workdir / "certs"
    certs.mkdir(parents=True, exist_ok=True)
    os.chmod(certs, 0o777)
    kt = ["run", "--rm", "--user", "root", "--entrypoint", "keytool", "-v",
          f"{certs}:/certs", IMAGE]
    _docker(*kt, "-genkeypair", "-alias", "gm", "-keyalg", "RSA", "-keysize", "2048",
            "-validity", "2", "-dname", "CN=localhost", "-ext",
            "SAN=dns:localhost,ip:127.0.0.1", "-storetype", "PKCS12",
            "-keystore", "/certs/gm.p12", "-storepass", STOREPASS, "-keypass", STOREPASS)
    _docker(*kt, "-exportcert", "-rfc", "-alias", "gm", "-keystore", "/certs/gm.p12",
            "-storepass", STOREPASS, "-file", "/certs/ca.pem")
    os.chmod(certs / "gm.p12", 0o644)
    users = ",".join(f"{a.split('@')[0]}:{p}@{a.split('@')[1]}" for a, p in USERS.items())
    opts = (f"-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 "
            f"-Dgreenmail.users={users} -Dgreenmail.users.login=email "
            f"-Dgreenmail.tls.keystore.file=/certs/gm.p12 "
            f"-Dgreenmail.tls.keystore.password={STOREPASS}")
    name = f"selfmcp-test-greenmail-{uuid.uuid4().hex[:8]}"
    _docker("run", "-d", "--rm", "--name", name, "-v", f"{certs}:/certs:ro",
            "-p", "127.0.0.1::3993", "-p", "127.0.0.1::3465", "-p", "127.0.0.1::3025",
            "-e", f"GREENMAIL_OPTS={opts}", IMAGE)
    try:
        gm = GreenMail(name, _port(name, 3993), _port(name, 3465), _port(name, 3025),
                       certs / "ca.pem")
        _wait_tls(gm.imaps_port, gm.ssl_context(), time.monotonic() + 60)
        return gm
    except BaseException:
        _docker("rm", "-f", name, check=False)
        raise

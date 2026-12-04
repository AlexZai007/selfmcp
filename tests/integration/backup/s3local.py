"""A local S3 endpoint over HTTPS for backup tests (ADR 0078): Versity S3 Gateway with a
POSIX backend, a certificate made at test time for one DNS name, credentials made at
test time. Nothing here is a real secret; ``stop`` removes the container (the bucket
data lives in the container only)."""

from __future__ import annotations

import datetime as dt
import os
import secrets
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

IMAGE = "versity/versitygw:v1.0.10"
PORT = 7070


@dataclass
class LocalS3:
    name: str  # container name = DNS alias on ``network``
    network: str
    host: str  # the name in the certificate
    ca: Path  # PEM of the self-signed certificate (restic --cacert)
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)

    @property
    def endpoint(self) -> str:
        return f"https://{self.host}:{PORT}"

    def target(self, bucket: str) -> dict[str, object]:
        """``target`` + ``secrets`` of a backup plan, as the setup API stores them."""
        return {"target": {"kind": "s3", "settings": {
            "bucket": bucket, "access_key_id": self.access_key, "endpoint": self.endpoint}},
            "secrets": {"secret_access_key": self.secret_key}}


def self_signed(out: Path, host: str, ips: tuple[str, ...] = ()) -> tuple[Path, Path]:
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = dt.datetime.now(dt.UTC)
    alt: list[x509.GeneralName] = [x509.DNSName(host)]
    alt += [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    out.mkdir(parents=True, exist_ok=True)
    crt, pem_key = out / "s3.crt", out / "s3.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem_key.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    pem_key.chmod(0o644)  # read by the gateway's user inside its container
    return crt, pem_key


def start(name: str, network: str, workdir: Path, *, host: str = "s3.backup.test",
          ip: str | None = None) -> LocalS3:
    crt, _key = self_signed(workdir / "s3-tls", host, (ip,) if ip else ())
    access, secret = "AK" + secrets.token_hex(8).upper(), secrets.token_urlsafe(24)
    argv = ["docker", "run", "-d", "--name", name, "--network", network,
            "--network-alias", host, "-v", f"{crt.parent}:/tls:ro",
            "-e", "ROOT_ACCESS_KEY_ID", "-e", "ROOT_SECRET_ACCESS_KEY"]
    if ip:
        argv += ["--ip", ip]
    argv += [IMAGE, "--port", f":{PORT}", "--cert", "/tls/s3.crt", "--key", "/tls/s3.key",
             "--quiet", "posix", "/tmp"]
    subprocess.run(argv, check=True, capture_output=True, text=True,
                   env=dict(os.environ, ROOT_ACCESS_KEY_ID=access,
                            ROOT_SECRET_ACCESS_KEY=secret))
    for _ in range(60):
        st = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name],
                            capture_output=True, text=True, check=False).stdout.strip()
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True,
                              check=False)
        if st == "true" and "error" not in (logs.stdout + logs.stderr).lower():
            time.sleep(1)
            break
        if st == "false":
            raise RuntimeError(f"the local S3 did not start: {logs.stderr[-500:]}")
        time.sleep(0.5)
    return LocalS3(name, network, host, crt, access, secret)


def stop(s3: LocalS3) -> None:
    subprocess.run(["docker", "rm", "-f", s3.name], capture_output=True, check=False)

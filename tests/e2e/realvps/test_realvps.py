"""Real VPS acceptance (ADR 0086, PLAN B2): checks a server the real installer set up.

Skipped unless ``SELFMCP_REAL_VPS=1`` and the server is named by
``SELFMCP_REAL_VPS_HOST`` / ``SELFMCP_REAL_VPS_KEY`` (see ``harness_realvps.py``; the
repository never holds an address or key). ``make realvps-e2e`` runs install (idempotent:
a re-run verifies, it does not issue new certificates), owner, token, then these tests.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import ssl
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get("SELFMCP_REAL_VPS") != "1"
                       or not os.environ.get("SELFMCP_REAL_VPS_HOST"),
                       reason="real VPS only (make realvps-e2e with SELFMCP_REAL_VPS_*)"),
]

sys.path.insert(0, str(Path(__file__).resolve().parent))


LE_PRODUCTION = "https://acme-v02.api.letsencrypt.org/directory"
_WILDCARD = ("0.0.0.0", "*", "[::]", "::")


def public_listen_ports(ss_out: str) -> set[int]:
    """TCP ports listening on every address (``ss -Htln``: state, recv-q, send-q, local)."""
    ports: set[int] = set()
    for line in ss_out.splitlines():
        cols = line.split()
        if len(cols) >= 4:
            addr, _, port = cols[3].rpartition(":")
            if addr.split("%")[0] in _WILDCARD and port.isdigit():
                ports.add(int(port))
    return ports


def public_published_ports(ports: str) -> set[int]:
    """Host ports Docker publishes on a non-loopback address (``docker ps`` Ports)."""
    out: set[int] = set()
    for m in re.finditer(r"([0-9.:\[\]]*):(\d+)(?:-\d+)?->", ports):
        addr = m.group(1).strip("[]")
        if not (addr.startswith("127.") or addr == "::1"):
            out.add(int(m.group(2)))
    return out


@pytest.fixture(scope="module")
def h() -> Any:
    import harness_realvps

    if not harness_realvps.TOKEN_FILE.exists() or not harness_realvps.OWNER_FILE.exists():
        pytest.fail("run `make realvps-install` first (owner and token are missing)")
    return harness_realvps


def test_certificate_is_publicly_trusted_lets_encrypt(h: Any) -> None:
    """Production LE certificate for the sslip.io name, verified with public roots only."""
    from urllib.parse import urlsplit

    name = urlsplit(h.url()).hostname
    assert name and name.endswith(".sslip.io"), name
    with socket.create_connection((name, 443), timeout=15) as raw, \
            h.tls().wrap_socket(raw, server_hostname=name) as s:
        cert = s.getpeercert()
    issuer = dict(x[0] for x in cert["issuer"])
    assert "Let's Encrypt" in issuer.get("organizationName", ""), issuer
    assert "STAGING" not in str(issuer).upper(), issuer
    sans = [v for k, v in cert.get("subjectAltName", ()) if k == "DNS"]
    assert name in sans, sans


def test_untrusted_root_is_refused(h: Any) -> None:
    """Sanity: the same handshake fails without public roots (no silent trust-all)."""
    from urllib.parse import urlsplit

    name = urlsplit(h.url()).hostname
    ctx = ssl.create_default_context(cadata=_self_signed_pem())
    with socket.create_connection((name, 443), timeout=15) as raw, \
            pytest.raises(ssl.SSLCertVerificationError):
        ctx.wrap_socket(raw, server_hostname=name)


def _self_signed_pem() -> str:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unrelated test root")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(n).issuer_name(n)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def test_mcp_smoke_with_static_token(h: Any) -> None:
    out = asyncio.run(h.smoke())
    assert out["healthz"]["status"] == 200, out["healthz"]
    assert out["unauthenticated"]["status"] == 401
    assert "resource_metadata" in out["unauthenticated"]["www_authenticate"]
    s = out["static_token"]
    assert s["initialize_status"] == 200 and s["initialized_status"] in (200, 202), s
    assert {"overview", "search_tools"} <= set(s["tools"]), s["tools"]
    for tool in ("overview", "search_tools"):
        assert s[tool]["status"] == 200 and not s[tool]["is_error"], s[tool]
        assert s[tool]["chars"] > 0, s[tool]
    assert out["sdk_auto"]["tools"] and not out["sdk_auto"]["overview_is_error"]


def test_oauth_dcr_pkce_flow(h: Any) -> None:
    out = asyncio.run(h.oauth())
    assert out["dcr_status"] == 201 and "S256" in (out["pkce_methods"] or [])
    assert out["authorize_get"] == 200 and out["iss_in_redirect"]
    assert out["token_status"] == 200 and out["token_type"].lower() == "bearer"
    assert out["mcp"]["initialize_status"] == 200 and out["mcp"]["tools"]
    assert not out["mcp"]["overview"]["is_error"]
    assert out["refresh_status"] == 200 and out["refresh_rotated"]
    assert out["after_refresh"] == 200
    assert out["code_reuse_status"] == 400  # a code works once ...
    assert out["after_code_reuse"] == 401  # ... and a replay revokes what it issued


def test_host_hardening(h: Any) -> None:
    from selfmcp_installer.ssh import KnownHosts, password_login_rejected

    host, _, _ = h.env()
    known = KnownHosts(h.HOME / ".selfmcp" / "known_hosts")
    for user in ("selfmcp", "probe-" + secrets.token_hex(3)):
        assert asyncio.run(password_login_rejected(host, 22, user, known_hosts=known)), user
    f = asyncio.run(h.facts())
    assert "passwordauthentication no" in f["sshd"]
    assert re.search(r"permitrootlogin (without|prohibit)-password", f["sshd"]), f["sshd"]
    assert "Status: active" in f["ufw"] and "deny (incoming)" in f["ufw"]
    for port in ("22/tcp", "80/tcp", "443/tcp"):
        assert port in f["ufw"], f["ufw"]
    assert "Currently failed" in f["fail2ban"], f["fail2ban"]
    assert "True" in f["vaultd_exclusive"], f["vaultd_exclusive"]
    hn = json.loads(f["hostname_json"])
    assert hn["issued"].get(hn["name"]) == LE_PRODUCTION, hn
    assert public_listen_ports(f["listeners"]) <= {22, 80, 443}, f["listeners"]
    for line in f["published"].splitlines():
        cname, _, ports = line.partition(" ")
        bound = public_published_ports(ports)
        assert not bound or ("caddy" in cname and bound <= {80, 443}), line
    services = dict(line.split(" ", 1) for line in f["compose_ps"].splitlines() if line)
    assert all(v.startswith("running") for v in services.values()), services
    assert {"app", "worker", "postgres", "caddy", "vaultd"} <= set(services), services


def test_owner_key_still_logs_in_as_root_and_admin(h: Any) -> None:
    """The provider-installed owner key keeps working for root (prohibit-password) and is
    the admin user's key too (ADR 0086)."""
    from selfmcp_installer.ssh import KnownHosts, connect, ensure_keypair

    host, key, _ = h.env()
    known = KnownHosts(h.HOME / ".selfmcp" / "known_hosts")

    async def who(user: str) -> str:
        async with await connect(host, 22, user, known_hosts=known,
                                 client_key=ensure_keypair(key)) as s:
            return (await s.run("id -un", sudo=False)).stdout.strip()

    assert asyncio.run(who("root")) == "root"
    assert asyncio.run(who("selfmcp")) == "selfmcp"


@pytest.mark.skipif(os.environ.get("SELFMCP_REAL_VPS_CONNECTORS") != "1",
                    reason="full profile only (REALVPS_CONNECTORS=1, ADR 0095)")
def test_full_profile_orchestrator_firewall_and_memory(h: Any) -> None:
    """ADR 0095: connectors on, the runner firewall loop on the host, and the bigger-host
    memory limits applied through the installer config (not by hand)."""
    f = asyncio.run(h.facts())
    services = dict(line.split(" ", 1) for line in f["compose_ps"].splitlines() if line)
    assert services.get("orchestrator", "").startswith("running healthy"), services
    assert f["runner_fw"].strip() == "active", f["runner_fw"]
    limits = {}
    for line in f["mem_limits"].splitlines():
        name, _, mem = line.strip().partition(" ")
        limits[name.strip("/")] = int(mem) // (1024 * 1024)
    want = {f"selfmcp-{k}-1": v for k, v in h.FULL_MEM_LIMITS.items()}
    assert {k: limits.get(k) for k in want} == want, limits

"""``make e2e-install``, provisioning part (PLAN M5, ARCH §13.4, ADR 0064).

A fresh fake VPS (root password login, nothing installed) goes through the daemon's
phases 1, 3 and 4 exactly as the installer runs them (``provision.phase_set``), with the
password typed into the (fake) wizard. Then: password SSH is refused for everyone, the
firewall/fail2ban/unattended-upgrades policy holds, the laptop probe ran, the hostname
chain issued staging then production certificates, vaultd runs with its own database
role and the worker with its own uid, the server copy of the state is the installer's.
Re-run changes nothing; the IP-certificate fallback and the own-domain branch are
exercised on the same server.

Needs Docker (privileged containers) and SELFMCP_E2E_INSTALL=1 (set by the make target).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m5,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_INSTALL") != "1",
                       reason="set by `make e2e-install` (needs Docker)"),
]

sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture(scope="module")
def h() -> Any:
    import harness_install

    harness_install.up()
    return harness_install


def flow(h: Any, extra: dict[str, Any], **kw: Any) -> Any:
    from selfmcp_installer.daemon import FlowContext, Host, SelfmcpHome

    run = h.run_dir()
    host = Host.current()
    host = Host(kind=host.kind, env={**host.env, "HOME": str(run), "USERPROFILE": str(run)})
    home = SelfmcpHome.of(host, run / ".selfmcp")
    home.root.mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(host=host, home=home, installer_version="0.1.0.dev0",
                      ssh_key_path=run / "id_ed25519", bundle_dir=h.ROOT / "deploy", **kw)
    ctx.extra["provision"] = extra
    return ctx


def new_state(h: Any) -> Any:
    from selfmcp_installer.contracts.state import InstallState, Target

    return InstallState(installer_version="0.1.0.dev0", os="macos",
                        target=Target(mode="cloud", host="127.0.0.1", ssh_port=h.SSH_PORT))


async def admin(h: Any, command: str) -> str:
    from selfmcp_installer.ssh import KnownHosts, connect, ensure_keypair

    run = h.run_dir()
    async with await connect("127.0.0.1", h.SSH_PORT, "selfmcp",
                             known_hosts=KnownHosts(run / ".selfmcp" / "known_hosts"),
                             client_key=ensure_keypair(run / "id_ed25519")) as s:
        return (await s.run(command, check=False)).stdout


def on_bed(h: Any, command: str) -> str:
    return asyncio.run(admin(h, command))


@pytest.fixture(scope="module")
def installed(h: Any) -> Any:
    from pydantic import SecretStr

    from selfmcp_installer.contracts.phase import step
    from selfmcp_installer.provision import phase_set
    from selfmcp_installer.testing.fakes import FakeWizard

    ctx = flow(h, h.provision_extra())
    state = new_state(h)
    ctx.home.save(state)
    phases = {p.id: p for p in phase_set.phases(ctx)}
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "cannot_check",
                                      "password": SecretStr(h.root_password())}})

    async def go() -> Any:
        s = state
        for pid in ("preflight", "ssh", "provision"):
            s = await step(phases[pid], s, wiz)
            print(pid, s.phases[pid].status, s.phases[pid].message or "")
            assert s.phases[pid].status == "done", s.phases[pid].message
        return s

    final = asyncio.run(go())
    print("\n".join(wiz.lines))
    return final, ctx, wiz


def test_phases_done_with_canonical_url(installed: Any, h: Any) -> None:
    state, _, wiz = installed
    assert state.target.canonical_url == f"https://{h.SSLIP}/mcp"
    assert state.target.host_fingerprint.startswith("SHA256:")
    assert state.phases["ssh"].detail["key_login"] is True
    assert state.phases["provision"].detail["hostname"] == "sslip"
    assert wiz.asked[0].id == "ssh"


def test_password_ssh_rejected(installed: Any, h: Any) -> None:
    from selfmcp_installer.ssh import AuthFailed, KnownHosts, connect, offered_auth_methods

    known = KnownHosts(h.run_dir() / ".selfmcp" / "known_hosts")

    async def attempts() -> dict[str, Any]:
        out: dict[str, Any] = {}
        for user in ("root", "selfmcp"):
            try:
                sess = await connect("127.0.0.1", h.SSH_PORT, user, known_hosts=known,
                                     password=h.root_password())
                await sess.close()
                out[user] = "accepted"
            except AuthFailed:
                out[user] = "refused"
        out["offered"] = sorted(await offered_auth_methods("127.0.0.1", h.SSH_PORT, "root",
                                                           known_hosts=known))
        return out

    got = asyncio.run(attempts())
    assert got == {"root": "refused", "selfmcp": "refused", "offered": ["publickey"]}
    assert "L" in on_bed(h, "passwd -S root").split()[1]


def test_host_policy(installed: Any, h: Any) -> None:
    facts = json.loads(on_bed(h, "cat /opt/selfmcp/provision.json"))
    steps = facts["steps"]
    assert steps["provider_probe"] == "ok"  # the laptop probe really ran (port map)
    assert {k for k, v in steps.items() if v in ("skipped", "unavailable")} <= {
        "swapfile", "ntp", "reboot", "owner_bootstrap"}
    ufw = on_bed(h, "ufw status")
    assert "Status: active" in ufw and "22/tcp" in ufw and "443/tcp" in ufw
    assert "Currently banned" in on_bed(h, "fail2ban-client status sshd")
    apt = on_bed(h, "apt-config dump Unattended-Upgrade")
    assert 'Automatic-Reboot "false"' in apt and "-updates" not in apt
    major = on_bed(h, "docker version --format '{{.Server.Version}}'").split(".")[0]
    assert int(major) >= 26


def test_staging_then_production_certificate(installed: Any, h: Any) -> None:
    from selfmcp_installer.provision import tls

    record = json.loads(on_bed(h, "cat /opt/selfmcp/hostname.json"))
    assert record["kind"] == "sslip" and record["issued"] == {h.SSLIP: h.PROD_CA}
    stored = on_bed(h, "cd /opt/selfmcp && docker compose exec -T caddy find "
                       f"/data/caddy/certificates -name {h.SSLIP}.crt")
    assert f"/{tls.issuer_key(h.STAGING_CA)}/" in stored   # staging first
    assert f"/{tls.issuer_key(h.PROD_CA)}/" in stored      # then production
    code, err = h.https_status(f"https://{h.SSLIP}/healthz", h.issuing_root(15000))
    assert code == 200, err
    code, _ = h.https_status(f"https://{h.SSLIP}/healthz", h.issuing_root(15001))
    assert code == 0  # the served certificate is not the staging one


def test_vaultd_role_and_worker_uid(installed: Any, h: Any) -> None:
    ps = on_bed(h, "cd /opt/selfmcp && docker compose ps --format json")
    states = {json.loads(ln)["Service"]: json.loads(ln) for ln in ps.splitlines()
              if ln.startswith("{")}
    assert states["vaultd"]["State"] == "running" and states["vaultd"]["Health"] == "healthy"
    owner = on_bed(h, "cd /opt/selfmcp && docker compose exec -T postgres psql -U selfmcp "
                      "-d selfmcp -tAc \"SELECT tableowner FROM pg_tables WHERE tablename="
                      "'vault_meta'\"")
    assert owner.strip() == "selfmcp_vault"
    user = on_bed(h, "cd /opt/selfmcp && docker inspect -f '{{.Config.User}}' "
                     "$(docker compose ps -q worker)")
    assert user.strip() == "10002:10001"
    logs = on_bed(h, "cd /opt/selfmcp && docker compose logs --no-log-prefix vaultd")
    storage = [ln for ln in logs.splitlines() if "storage:" in ln]
    print(storage[-1] if storage else "no storage line")
    assert storage and "'role': 'selfmcp_vault'" in storage[-1]


def _psql(h: Any, query: str) -> str:
    return on_bed(h, "cd /opt/selfmcp && docker compose exec -T postgres psql -U selfmcp "
                     f"-d selfmcp -tAc {json.dumps(query)}").strip()


def test_app_connects_as_its_own_non_superuser_role(installed: Any, h: Any) -> None:
    """ADR 0070: app and worker hold only the app role's URL; their live sessions are that
    role; it is no superuser and cannot read the vault tables. The owner's password is in
    the one-shot migrate service only."""
    for svc in ("app", "worker"):
        url = on_bed(h, "cd /opt/selfmcp && docker compose exec -T " + svc +
                        " printenv SELFMCP_DATABASE_URL").strip()
        assert url.startswith("postgresql://selfmcp_app:"), svc
        env = on_bed(h, f"cd /opt/selfmcp && docker compose exec -T {svc} env")
        assert "POSTGRES_PASSWORD" not in env, svc
    assert _psql(h, "SELECT rolsuper::text || rolcreaterole::text || rolcreatedb::text "
                    "FROM pg_roles WHERE rolname = 'selfmcp_app'") == "falsefalsefalse"
    sessions = _psql(h, "SELECT DISTINCT usename FROM pg_stat_activity WHERE "
                        "datname = 'selfmcp' AND backend_type = 'client backend' AND "
                        "usename <> 'selfmcp'").split()
    assert "selfmcp_app" in sessions and set(sessions) <= {"selfmcp_app", "selfmcp_vault"}
    assert _psql(h, "SELECT count(*) FROM pg_tables t WHERE t.tablename LIKE 'vault\\_%' "
                    "AND has_table_privilege('selfmcp_app', quote_ident(t.schemaname) || "
                    "'.' || quote_ident(t.tablename), 'SELECT')") == "0"
    assert _psql(h, "SELECT has_table_privilege('selfmcp_app', 'device', 'INSERT')") == "t"


def test_vault_tables_readable_by_vaultd_only(installed: Any, h: Any) -> None:
    """Closes ADR 0049/0064 "Not done": only vaultd's role reads the vault tables; the
    database owner (migrations only) is reported apart as the administrator."""
    logs = on_bed(h, "cd /opt/selfmcp && docker compose logs --no-log-prefix vaultd")
    storage = [ln for ln in logs.splitlines() if "storage:" in ln]
    assert storage and "'exclusive': True" in storage[-1], storage[-1:]
    assert "'admin': ['selfmcp']" in storage[-1]


def test_server_copy_is_the_installer_state(installed: Any, h: Any) -> None:
    from selfmcp_installer.contracts.state import load_state

    state, _, _ = installed
    raw = on_bed(h, "cat /opt/selfmcp/install-state.json")
    server = load_state(raw)
    assert server.install_id == state.install_id
    assert h.root_password() not in raw


def test_rerun_changes_nothing(installed: Any, h: Any) -> None:
    from selfmcp_installer.provision import provision

    _, ctx, _ = installed
    state, _, _ = installed
    from selfmcp_installer.provision.phase_set import Settings

    report = asyncio.run(provision(Settings.of(ctx).config(state)))
    print(report.summary())
    assert set(report.changed) <= {"state"}, report.changed
    assert report.url == f"https://{h.SSLIP}"


def test_ip_certificate_fallback(installed: Any, h: Any) -> None:
    """sslip.io does not resolve (laptop DNS) -> certificate for the IP itself."""
    from selfmcp_installer.provision import provision
    from selfmcp_installer.provision.phase_set import Settings

    state, ctx, _ = installed
    cfg = Settings.of(ctx).config(state).model_copy(update={"dns_overrides": {}})
    report = asyncio.run(provision(cfg))
    print(report.summary())
    assert report.url == f"https://{h.BED_IP}" and report.hostname_kind == "ip"
    code, err = h.https_status(f"https://{h.BED_IP}/healthz", h.issuing_root(15000))
    assert code == 200, err
    env = on_bed(h, "grep ^SELFMCP_PUBLIC_URL= /opt/selfmcp/.env")
    assert env.strip() == f"SELFMCP_PUBLIC_URL=https://{h.BED_IP}"


def test_own_domain_first(installed: Any, h: Any) -> None:
    from selfmcp_installer.provision import provision
    from selfmcp_installer.provision.phase_set import Settings

    state, ctx, _ = installed
    cfg = Settings.of(ctx).config(state).model_copy(update={
        "site_address": h.DOMAIN, "dns_overrides": {h.DOMAIN: h.BED_IP, h.SSLIP: h.BED_IP}})
    # A re-run keeps the working IP install; only the owner's "change hostname" moves it.
    kept = asyncio.run(provision(cfg))
    assert kept.url == f"https://{h.BED_IP}" and kept.hostname_kind == "ip"
    assert any("from the panel" in n for n in kept.notes)
    cfg = cfg.model_copy(update={"hostname_change": True})
    report = asyncio.run(provision(cfg))
    print(report.summary())
    assert report.url == f"https://{h.DOMAIN}" and report.hostname_kind == "domain"
    code, err = h.https_status(f"https://{h.DOMAIN}/healthz", h.issuing_root(15000))
    assert code == 200, err

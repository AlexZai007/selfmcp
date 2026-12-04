"""M5 provisioning steps (ADR 0064): updates policy, fail2ban, Docker version, the laptop
port probe, the vaultd overlay with its own database role, the server state copy."""

from __future__ import annotations

import asyncio
import json
import ssl
from pathlib import Path
from typing import Any

import pytest
from provision_fakes import BUNDLE, FakeRemote, res

from selfmcp_installer.provision import NeedsUser, ProvisionConfig, ProvisionError, render
from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision.runner import laptop_probe

pytestmark = pytest.mark.m5


def ctx_for(cfg_data: dict[str, Any], remote: FakeRemote, **kw: Any) -> st.StepContext:
    return st.StepContext(ProvisionConfig.model_validate({**cfg_data, **kw}), remote,
                          in_container=True)


# ---------------------------------------------------------------- unattended upgrades
async def test_unattended_upgrades_security_only(cfg_data: dict[str, Any]) -> None:
    dump = ('Unattended-Upgrade::Allowed-Origins:: "${distro_id}:${distro_codename}-security";\n'
            'Unattended-Upgrade::Automatic-Reboot "false";\n')
    r = FakeRemote().on(r"apt-config dump", dump).on(r"is-enabled", 1)
    ctx = ctx_for(cfg_data, r)
    assert (await st.unattended_upgrades(ctx)).status == "changed"
    policy = r.files["/etc/apt/apt.conf.d/52selfmcp-unattended-upgrades"].decode()
    assert "#clear Unattended-Upgrade::Allowed-Origins;" in policy
    assert 'Automatic-Reboot "false"' in policy and "-updates" not in policy
    r.on(r"is-enabled", 0)
    assert (await st.unattended_upgrades(ctx)).status == "ok"
    r.on(r"apt-config dump", dump + 'Unattended-Upgrade::Allowed-Origins:: '
         '"${distro_id}:${distro_codename}-updates";\n')
    with pytest.raises(ProvisionError, match="security-only"):
        await st.unattended_upgrades(ctx)


def test_base_packages_include_unattended_upgrades() -> None:
    assert "unattended-upgrades" in st.BASE_PACKAGES


# ---------------------------------------------------------------- fail2ban
async def test_fail2ban_jail_uses_sshd_ports(cfg_data: dict[str, Any]) -> None:
    r = (FakeRemote().on(r"dpkg-query", "")
         .on(r"sshd -T", "port 22\nport 2222\n")
         .on(r"SSH_CONNECTION", "172.17.0.1\n"))
    ctx = ctx_for(cfg_data, r)
    result = await st.fail2ban(ctx)
    assert result.status == "changed" and "never bans the test host 172.17.0.1" in result.detail
    assert r.ran("install --no-install-recommends fail2ban")
    jail = r.files["/etc/fail2ban/jail.d/00-selfmcp.local"].decode()
    assert "port = 22,2222" in jail and "ignoreip = 127.0.0.1/8 ::1 172.17.0.1" in jail
    assert "maxretry = 5" in jail


async def test_fail2ban_prod_bans_everyone_else(cfg_data: dict[str, Any]) -> None:
    r = (FakeRemote().on(r"dpkg-query", "install ok installed")
         .on(r"sshd -T", "port 22\n").on(r"SSH_CONNECTION", "203.0.113.5\n"))
    ctx = ctx_for(cfg_data, r, env="prod", extra_hosts={}, acme_root=None,
                  acme_ca=None)
    await st.fail2ban(ctx)
    jail = r.files["/etc/fail2ban/jail.d/00-selfmcp.local"].decode()
    assert "203.0.113.5" not in jail and not r.ran("install --no-install-recommends fail2ban")


async def test_fail2ban_must_come_up(cfg_data: dict[str, Any], monkeypatch: Any) -> None:
    r = (FakeRemote().on(r"dpkg-query", "install ok installed").on(r"sshd -T", "port 22\n")
         .on(r"fail2ban-client status sshd", 1))

    async def instant(_: float) -> None:
        return None

    monkeypatch.setattr(st.asyncio, "sleep", instant)
    with pytest.raises(ProvisionError, match="sshd jail"):
        await st.fail2ban(ctx_for(cfg_data, r))


def test_docker_version_parse() -> None:
    assert st.parse_version("27.3.1") == (27, 3)
    assert st.parse_version("v26.0.0-rc1") == (26, 0)
    assert st.parse_version("") == (0, 0)


# ---------------------------------------------------------------- port probe
async def test_probe_with_banner_and_provider_links(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"ss -Hltn", "")
    seen: list[tuple[int, bytes | None]] = []

    async def probe(port: int, banner: bytes | None) -> bool:
        seen.append((port, banner))
        return port == 80

    ctx = ctx_for(cfg_data, r, probe_port_map={80: 8098, 443: 8453})
    with pytest.raises(NeedsUser) as err:
        await st.provider_probe(ctx, probe)  # fakevps with a port map: probe runs
    assert "open port 443 (TCP, inbound)" in str(err.value)
    assert "Hetzner: https://" in str(err.value)
    banner = seen[0][1]
    assert banner is not None and banner.startswith(b"selfmcp-probe ")
    responder = next(c for c in r.commands if "systemd-run" in c)
    assert banner.decode().strip() in responder
    assert r.ran("systemctl stop selfmcp-port-probe")


async def test_probe_uses_protocols_when_caddy_listens(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"ss -Hltn", "LISTEN 0 4096 *:443 *:*\n")
    seen: list[bytes | None] = []

    async def probe(port: int, banner: bytes | None) -> bool:
        seen.append(banner)
        return True

    result = await st.provider_probe(ctx_for(cfg_data, r, probe_port_map={80: 1, 443: 2}),
                                     probe)
    assert seen == [None, None] and "HTTP and TLS" in result.detail
    assert not r.ran("systemd-run")


async def _serve(handler: Any) -> tuple[asyncio.AbstractServer, int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_laptop_probe_against_real_sockets() -> None:
    async def banner(_: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.write(b"selfmcp-probe abc\n")
        await w.drain()
        w.close()

    async def http(rd: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await rd.readuntil(b"\r\n\r\n")
        w.write(b"HTTP/1.1 308 Permanent Redirect\r\n\r\n")
        await w.drain()
        w.close()

    async def drop(_: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.close()  # a port proxy with nothing behind it

    servers = []
    try:
        s1, p1 = await _serve(banner)
        s2, p2 = await _serve(http)
        s3, p3 = await _serve(drop)
        servers += [s1, s2, s3]
        assert await laptop_probe("127.0.0.1", p1, b"selfmcp-probe abc\n")
        assert not await laptop_probe("127.0.0.1", p1, b"selfmcp-probe xyz\n")
        assert await laptop_probe("127.0.0.1", p2, None)
        assert not await laptop_probe("127.0.0.1", p3, None)
        assert not await laptop_probe("127.0.0.1", p3, b"selfmcp-probe abc\n")
    finally:
        for s in servers:
            s.close()


async def test_laptop_probe_tls(tmp_path: Path, monkeypatch: Any) -> None:
    """443 without a banner: an accepted-then-dropped connection is a no; a TLS alert or
    handshake is a yes."""
    async def drop(_: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.close()

    server, port = await _serve(drop)
    real = asyncio.open_connection

    async def redirect(host: str, p: int, **kw: Any) -> Any:
        return await real(host, port if p == 443 else p, **kw)

    monkeypatch.setattr(asyncio, "open_connection", redirect)
    try:
        assert not await laptop_probe("127.0.0.1", 443, None, budget=2)

        async def alert(host: str, p: int, **kw: Any) -> Any:
            raise ssl.SSLError(1, "tlsv1 alert internal error")

        monkeypatch.setattr(asyncio, "open_connection", alert)
        assert await laptop_probe("127.0.0.1", 443, None, budget=2)
    finally:
        server.close()


# ---------------------------------------------------------------- vaultd
def test_vault_is_on_by_default(cfg_data: dict[str, Any]) -> None:
    data = {**cfg_data, "vault": True}
    cfg = ProvisionConfig.model_validate(data)
    assert cfg.images["vaultd"].ref == "selfmcp-vaultd:dev"
    assert cfg.vault_overlay_dir == BUNDLE.parent / "packages" / "vaultd"
    env = render.parse_env(render.render_compose_env(cfg, {}))
    assert env["COMPOSE_FILE"] == ("compose.yaml:compose.vaultd.yaml:compose.peers.yaml:"
                                   "compose.override.yaml")
    assert len(env["SELFMCP_VAULTD_DB_PASSWORD"]) == 48
    assert "SELFMCP_VAULTD_DATABASE_URL" not in env  # shared role until db-role ran
    with_role = render.parse_env(render.render_compose_env(cfg, env, vault_role=True))
    assert with_role["SELFMCP_VAULTD_DB_PASSWORD"] == env["SELFMCP_VAULTD_DB_PASSWORD"]
    assert with_role["SELFMCP_VAULTD_DATABASE_URL"] == (
        f"postgresql://selfmcp_vault:{env['SELFMCP_VAULTD_DB_PASSWORD']}@postgres:5432/selfmcp")
    kept = render.parse_env(render.render_compose_env(cfg, with_role))
    assert kept["SELFMCP_VAULTD_DATABASE_URL"] == with_role["SELFMCP_VAULTD_DATABASE_URL"]


def test_vault_needs_its_overlays(cfg_data: dict[str, Any], tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"lacks compose\.vaultd\.yaml"):
        ProvisionConfig.model_validate({**cfg_data, "vault": True,
                                        "vault_bundle_dir": tmp_path})
    with pytest.raises(ValueError, match="vaultd needs vault"):
        ProvisionConfig.model_validate({**cfg_data, "images": {"vaultd": {"ref": "x:1"}}})


async def test_deploy_files_ship_the_vault_overlays(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    ctx = ctx_for(cfg_data, r, vault=True)
    await st.deploy_files(ctx)
    peers = r.files["/opt/selfmcp/compose.peers.yaml"].decode()
    assert 'user: "10002:10001"' in peers  # the worker's own uid (ADR 0049)
    assert "/opt/selfmcp/compose.vaultd.yaml" in r.files
    assert (await st.deploy_files(ctx)).status == "ok"


async def test_vault_db_role_first_run_then_ok(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"SELECT tableowner", "selfmcp\n")
    ctx = ctx_for(cfg_data, r, vault=True)
    await st.deploy_files(ctx)
    result = await st.vault_db_role(ctx)
    assert result.status == "changed"
    env = render.parse_env(r.files["/opt/selfmcp/.env"].decode())
    assert env["SELFMCP_VAULTD_DATABASE_URL"].startswith("postgresql://selfmcp_vault:")
    run = next(c for c in r.commands if "vaultd db-role" in c)
    assert "-e SELFMCP_VAULTD_ADMIN_DATABASE_URL vaultd db-role" in run
    assert env["POSTGRES_PASSWORD"] not in run  # only through the environment
    assert r.ran("up -d vaultd")
    r.on(r"SELECT tableowner", "selfmcp_vault\n")
    assert (await st.vault_db_role(ctx)).status == "ok"


async def test_vault_db_role_needs_the_tables(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"SELECT tableowner", "")
    with pytest.raises(ProvisionError, match="migration"):
        await st.vault_db_role(ctx_for(cfg_data, r, vault=True))
    off = await st.vault_db_role(ctx_for(cfg_data, FakeRemote()))
    assert off.status == "ok" and off.detail == "off (vault: false)"  # never a "skip"


# ---------------------------------------------------------------- server state copy
async def test_write_state_stores_the_server_copy_verbatim(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    ctx = ctx_for(cfg_data, r)
    copy = {"schema": "selfmcp.install-state", "version": 1, "phases": {}}
    steps = [st.StepResult("docker", "changed")]
    await st.write_state(ctx, steps, "0.1.0", copy)
    assert json.loads(r.files["/opt/selfmcp/install-state.json"]) == copy
    facts = json.loads(r.files["/opt/selfmcp/provision.json"])
    assert facts["steps"] == {"docker": "changed"} and facts["url"] == "https://selfmcp.test"


async def test_write_state_m1_summary_without_installer(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    ctx = ctx_for(cfg_data, r)
    await st.write_state(ctx, [st.StepResult("docker", "changed")], "0.1.0")
    data = json.loads(r.files["/opt/selfmcp/install-state.json"])
    assert data["site"] == "selfmcp.test" and data["steps"] == {"docker": "changed"}
    assert (await st.write_state(ctx, [st.StepResult("docker", "ok")], "0.1.0")).status == "ok"


def test_fakevps_still_skips_only_the_allowed_list() -> None:
    from selfmcp_installer.provision import FAKEVPS_SKIPS

    assert {"swapfile", "ntp", "reboot", "provider_probe"} == FAKEVPS_SKIPS
    assert res("x").ok


async def test_new_caddyfile_restarts_a_running_caddy(cfg_data: dict[str, Any]) -> None:
    """`compose up` does not recreate Caddy for a bind-mounted Caddyfile."""
    r = FakeRemote().on(r"up -d", " Container selfmcp-caddy-1  Running\n")
    ctx = ctx_for(cfg_data, r)
    await st.deploy_files(ctx)
    result = await st.compose_up(ctx)
    assert result.status == "changed" and r.ran("restart caddy")
    r.commands.clear()
    await st.deploy_files(ctx)  # nothing new
    assert (await st.compose_up(ctx)).status == "ok" and not r.ran("restart caddy")


# ---------------------------------------------------------------- backup job (ADR 0078)
async def test_backup_job_only_with_a_backup_image(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    res_ = await st.backup_job(ctx_for(cfg_data, r))
    assert res_.status == "ok" and not r.files and "not scheduled" in res_.detail
    ctx = ctx_for(cfg_data, r, images={"backup": {"ref": "selfmcp-backup:test"}},
                  deploy_dir="/srv/selfmcp")
    r.on(r"is-enabled", 1)
    assert (await st.backup_job(ctx)).status == "changed"
    assert r.files["/usr/local/sbin/selfmcp-backup"].startswith(b"#!/bin/sh")
    unit = r.files["/etc/systemd/system/selfmcp-backup.service"].decode()
    assert "Environment=SELFMCP_DEPLOY_DIR=/srv/selfmcp\n" in unit
    assert "OnCalendar" in r.files["/etc/systemd/system/selfmcp-backup.timer"].decode()
    assert r.ran("systemctl enable --now selfmcp-backup.timer selfmcp-backup-check.timer")
    env = render.render_compose_env(ctx.cfg, {}, public_url="https://selfmcp.test")
    assert "SELFMCP_BACKUP_IMAGE=selfmcp-backup:test" in env
    written, _ = await st.write_deploy_files(ctx)
    assert "compose.backup.yaml" in written
    r.on(r"is-enabled", 0)
    n = len(r.commands)
    assert (await st.backup_job(ctx)).status == "ok"  # nothing new to do
    assert not any("enable --now" in c for c in r.commands[n:])


# ---------------------------------------------------------------- updater wiring (ADR 0082)
async def test_updater_overlay_token_and_feed_only_with_an_updater_image(
        cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    plain = ctx_for(cfg_data, r)
    env = render.render_compose_env(plain.cfg, {}, public_url="https://selfmcp.test")
    assert "SELFMCP_UPDATER" not in env and "compose.updater.yaml" not in env
    written, _ = await st.write_deploy_files(plain)
    assert "compose.ops.yaml" in written and "compose.updater.yaml" not in written

    r = FakeRemote()
    ctx = ctx_for(cfg_data, r, images={"updater": {"ref": "selfmcp-updater:test"}},
                  deploy_dir="/srv/selfmcp", updater_feed="https://feed.example/stable")
    first = render.parse_env(render.render_compose_env(ctx.cfg, {}))
    assert first["SELFMCP_UPDATER_IMAGE"] == "selfmcp-updater:test"
    assert first["SELFMCP_UPDATER_FEED"] == "https://feed.example/stable"
    assert first["SELFMCP_STACK_DIR"] == "/srv/selfmcp"
    assert "compose.updater.yaml" in first["COMPOSE_FILE"].split(":")
    token = first["SELFMCP_UPDATER_TOKEN"]
    assert len(token) >= 32
    again = render.parse_env(render.render_compose_env(ctx.cfg, first))
    assert again["SELFMCP_UPDATER_TOKEN"] == token  # generated once, then kept
    written, _ = await st.write_deploy_files(ctx)
    assert {"compose.updater.yaml", "compose.ops.yaml"} <= set(written)


def test_updater_feed_rules(cfg_data: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="needs an updater image"):
        ProvisionConfig.model_validate({**cfg_data, "updater_feed": "https://f.example"})
    with pytest.raises(ValueError, match="https"):
        ProvisionConfig.model_validate({
            **cfg_data, "env": "prod", "updater_feed": "http://f.example",
            "images": {**cfg_data.get("images", {}),
                       "updater": {"ref": "selfmcp-updater:test"}}})

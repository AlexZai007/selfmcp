"""Provisioning steps against a scripted remote: decisions, idempotency, safety checks."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from provision_fakes import BUNDLE, FakeRemote, res

from selfmcp_installer.provision import FAKEVPS_SKIPS, NeedsUser, ProvisionConfig, ProvisionError
from selfmcp_installer.provision import steps as st

OS_RELEASE = 'ID=ubuntu\nVERSION_ID="24.04"\n'
HARDENED = ("passwordauthentication no\nkbdinteractiveauthentication no\n"
            "permitrootlogin without-password\nport 22\n")


def ctx_for(cfg_data: dict[str, Any], remote: FakeRemote, *, container: bool = True,
            **kw: Any) -> st.StepContext:
    cfg = ProvisionConfig.model_validate({**cfg_data, **kw})
    return st.StepContext(cfg, remote, in_container=container)


def ubuntu(remote: FakeRemote, mem_kb: int = 8_000_000, cgroup: str = "max") -> FakeRemote:
    return (remote.on(r"cat /etc/os-release", OS_RELEASE)
            .on(r"uname -m", "aarch64\n")
            .on(r"cat /proc/meminfo", f"MemTotal:       {mem_kb} kB\n")
            .on(r"memory.max", cgroup + "\n")
            .on(r"df -Pk", "50000000\n"))


# ---------------------------------------------------------------- preflight
async def test_preflight_accepts_ubuntu_2404_with_cgroup_limit(cfg_data: dict[str, Any]) -> None:
    r = ubuntu(FakeRemote(), cgroup=str(2 * 1024**3))
    result = await st.preflight(ctx_for(cfg_data, r))
    assert result.status == "ok" and "2.0 GB RAM" in result.detail


async def test_preflight_accepts_ubuntu_2604(cfg_data: dict[str, Any]) -> None:
    """ADR 0086: 26.04 LTS provisioned end to end on a real VPS."""
    r = ubuntu(FakeRemote()).on(r"os-release", 'ID=ubuntu\nVERSION_ID="26.04"\n')
    result = await st.preflight(ctx_for(cfg_data, r))
    assert result.status == "ok" and result.detail.startswith("ubuntu 26.04")


async def test_preflight_refuses_small_or_wrong_hosts(cfg_data: dict[str, Any]) -> None:
    with pytest.raises(ProvisionError, match=r"1\.8 GB"):
        await st.preflight(ctx_for(cfg_data, ubuntu(FakeRemote(), cgroup=str(1024**3))))
    r = ubuntu(FakeRemote()).on(r"os-release", 'ID=debian\nVERSION_ID="12"\n')
    with pytest.raises(ProvisionError, match=r"Ubuntu 24\.04 or 26\.04"):
        await st.preflight(ctx_for(cfg_data, r))
    r = ubuntu(FakeRemote()).on(r"os-release", 'ID=ubuntu\nVERSION_ID="22.04"\n')
    with pytest.raises(ProvisionError, match=r"found ubuntu 22\.04"):
        await st.preflight(ctx_for(cfg_data, r))
    with pytest.raises(ProvisionError, match="not a container"):
        await st.preflight(ctx_for(cfg_data, ubuntu(FakeRemote()), container=False))


async def test_detect_container() -> None:
    assert await st.detect_container(FakeRemote().on("detect-virt", "docker\n"))
    assert not await st.detect_container(FakeRemote().on("detect-virt", "none\n"))


# ---------------------------------------------------------------- skips
async def test_fakevps_skips_exactly_the_allowed_list(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    ctx = ctx_for(cfg_data, r)
    results = [await st.swapfile(ctx), await st.ntp(ctx), await st.reboot(ctx),
               await st.provider_probe(ctx, _never_probe)]
    assert {x.name for x in results} == FAKEVPS_SKIPS
    assert all(x.status == "skipped" for x in results)
    assert r.commands == []  # skipped steps never touch the host


async def test_prod_never_skips(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"swapon --show", 1).on(r"NTP --value", "no\n")
    ctx = ctx_for(cfg_data, r, env="prod", container=False)
    assert (await st.swapfile(ctx)).status == "changed"
    assert r.ran("fallocate -l 2G /swapfile")
    assert (await st.ntp(ctx)).status == "changed"
    assert (await st.reboot(ctx)).status == "ok"


async def _never_probe(port: int, banner: bytes | None) -> bool:
    raise AssertionError("must not probe on a fake VPS")


async def test_provider_probe_needs_user_when_ports_closed(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"ss -Hltn", "")

    async def closed(port: int, banner: bytes | None) -> bool:
        return False

    ctx = ctx_for(cfg_data, r, env="prod", container=False)
    with pytest.raises(NeedsUser, match="open ports 80 and 443"):
        await st.provider_probe(ctx, closed)
    assert r.ran("systemd-run --quiet --unit=selfmcp-port-probe")
    assert r.ran("systemctl stop selfmcp-port-probe")


async def test_provider_probe_fails_plainly_when_the_responder_did_not_start(
        cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"ss -Hltn", "").on(r"is-active --quiet selfmcp-port-probe", 3)

    async def open_(port: int, banner: bytes | None) -> bool:
        raise AssertionError("must not report ports as closed without a responder")

    ctx = ctx_for(cfg_data, r, env="prod", container=False)
    with pytest.raises(ProvisionError, match="responder did not start"):
        await st.provider_probe(ctx, open_)


def test_responder_falls_back_to_ipv4() -> None:
    code = st.responder_code("x")
    compile(code, "responder", "exec")
    assert "except OSError:" in code and "AF_INET)" in code and "'0.0.0.0'" in code


# ---------------------------------------------------------------- admin user
async def test_admin_user_idempotent(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote(user="root").on(r"^id -u", 1).on(r"getent passwd", "/home/selfmcp\n")
    ctx = ctx_for(cfg_data, r)
    first = await st.admin_user(ctx, "ssh-ed25519 AAAAkey selfmcp-installer")
    assert first.status == "changed"
    assert r.ran("useradd --create-home")
    assert r.files["/home/selfmcp/.ssh/authorized_keys"].endswith(b"selfmcp-installer\n")
    # second run: user exists, sudoers + key already there
    r.on(r"^id -u", 0)
    r.files["/etc/sudoers.d/90-selfmcp"] = b"selfmcp ALL=(ALL) NOPASSWD:ALL\n"
    assert (await st.admin_user(ctx, "ssh-ed25519 AAAAkey selfmcp-installer")).status == "ok"


# ---------------------------------------------------------------- sshd
def sshd_remote(effective: str = HARDENED, root_status: str = "root L 2026-01-01",
                daemon: str = "current") -> FakeRemote:
    return (FakeRemote().on(r"^sshd -T", effective).on(r"passwd -S root", root_status + "\n")
            .on(r"ActiveEnterTimestamp", daemon + "\n"))


async def _rejected() -> bool:
    return True


async def test_sshd_hardening_first_run(cfg_data: dict[str, Any]) -> None:
    r = sshd_remote(root_status="root P 2026-01-01")
    reconnects: list[int] = []

    async def reconnect() -> None:
        reconnects.append(1)

    result = await st.sshd_hardening(ctx_for(cfg_data, r), reconnect, _rejected)
    assert result.status == "changed"
    assert r.files[st.SSHD_DROPIN] == st.unix_text((BUNDLE / "host/00-selfmcp.conf").read_bytes())
    keys = ("sshd -t", "systemd-run", "systemctl restart ssh",
            f"systemctl stop {st.REVERT_UNIT}.timer", "passwd -l")
    order = [c for c in r.commands
             if c.startswith(keys) and not c.endswith("true")]  # skip stale-unit cleanup
    assert "sshd -t" in order[0]
    assert "--on-active=120" in order[1]                        # revert armed before restart
    assert order[2] == "systemctl restart ssh"
    assert reconnects == [1]                                     # fresh key login proven ...
    assert order[3] == f"systemctl stop {st.REVERT_UNIT}.timer"  # ... before disarming
    assert "passwd -l root" in order[-1]
    stop = r.commands.index(f"systemctl stop {st.REVERT_UNIT}.timer")
    assert r.commands[stop + 1] == f"systemctl is-active {st.REVERT_UNIT}.timer"


async def test_sshd_hardening_fails_when_revert_timer_survives(cfg_data: dict[str, Any]) -> None:
    """A timer that cannot be cancelled would bring password login back in 2 minutes."""
    r = sshd_remote().on(rf"^systemctl stop {st.REVERT_UNIT}\.timer$", 5)
    with pytest.raises(Exception, match="systemctl stop"):
        await st.sshd_hardening(ctx_for(cfg_data, r), _noop, _rejected)
    r2 = sshd_remote().on(rf"^systemctl is-active {st.REVERT_UNIT}\.timer$", "active\n")
    with pytest.raises(ProvisionError, match="still active"):
        await st.sshd_hardening(ctx_for(cfg_data, r2), _noop, _rejected)


async def test_sshd_rerun_restarts_a_stale_daemon(cfg_data: dict[str, Any]) -> None:
    """Drop-in in place but the running sshd predates it (run cut off before restart)."""
    r = sshd_remote(daemon="stale")
    r.files[st.SSHD_DROPIN] = st.unix_text((BUNDLE / "host/00-selfmcp.conf").read_bytes())
    reconnects: list[int] = []

    async def reconnect() -> None:
        reconnects.append(1)

    result = await st.sshd_hardening(ctx_for(cfg_data, r), reconnect, _rejected)
    assert result.status == "changed"
    assert r.ran("--on-active=120") and r.ran("systemctl restart ssh")
    assert reconnects == [1]


async def test_sshd_hardening_rerun_only_verifies(cfg_data: dict[str, Any]) -> None:
    r = sshd_remote()
    r.files[st.SSHD_DROPIN] = st.unix_text((BUNDLE / "host/00-selfmcp.conf").read_bytes())

    async def no_reconnect() -> None:
        raise AssertionError("no restart expected")

    result = await st.sshd_hardening(ctx_for(cfg_data, r), no_reconnect, _rejected)
    assert result.status == "ok"
    assert not r.ran("restart ssh")


@pytest.mark.parametrize("root", ["without-password", "prohibit-password", "yes"])
async def test_sshd_hardening_accepts_both_openssh_spellings(cfg_data: dict[str, Any],
                                                             root: str) -> None:
    """OpenSSH 10 (Ubuntu 26.04) prints ``prohibit-password`` (ADR 0086); ``yes`` fails."""
    r = sshd_remote(effective=HARDENED.replace("without-password", root))
    r.files[st.SSHD_DROPIN] = st.unix_text((BUNDLE / "host/00-selfmcp.conf").read_bytes())
    if root == "yes":
        with pytest.raises(ProvisionError, match="permitrootlogin"):
            await st.sshd_hardening(ctx_for(cfg_data, r), _noop, _rejected)
    else:
        assert (await st.sshd_hardening(ctx_for(cfg_data, r), _noop, _rejected)).status == "ok"


async def test_sshd_bad_dropin_is_removed(cfg_data: dict[str, Any]) -> None:
    r = sshd_remote().on(r"^sshd -t$", res("sshd -t", 255, err="bad option"))
    with pytest.raises(ProvisionError, match="sshd -t"):
        await st.sshd_hardening(ctx_for(cfg_data, r), _noop, _rejected)
    assert r.ran(f"rm -f {st.SSHD_DROPIN}")
    assert not r.ran("restart ssh")


async def _noop() -> None:
    return None


async def test_sshd_effective_config_and_password_are_asserted(cfg_data: dict[str, Any]) -> None:
    conf = st.unix_text((BUNDLE / "host/00-selfmcp.conf").read_bytes())
    r = sshd_remote(effective="passwordauthentication yes\n")
    r.files[st.SSHD_DROPIN] = conf
    with pytest.raises(ProvisionError, match="sshd -T"):
        await st.sshd_hardening(ctx_for(cfg_data, r), _noop, _rejected)

    async def accepted() -> bool:
        return False

    r2 = sshd_remote()
    r2.files[st.SSHD_DROPIN] = conf
    with pytest.raises(ProvisionError, match="still offers password login"):
        await st.sshd_hardening(ctx_for(cfg_data, r2), _noop, accepted)


# ---------------------------------------------------------------- docker
async def test_docker_installed_once(cfg_data: dict[str, Any]) -> None:
    r = (FakeRemote().on(r"docker compose version >/dev/null", 1).on(r"command -v dockerd", 1)
         .on(r"docker version --format", "27.3.1\n"))
    result = await st.docker(ctx_for(cfg_data, r))
    assert result.status == "changed" and "docker apt repository" in result.detail
    assert r.ran("download.docker.com") and r.ran("systemctl enable --now docker")
    r2 = FakeRemote().on(r"docker version --format", "28.0.4\n")
    assert (await st.docker(ctx_for(cfg_data, r2))).status == "ok"
    old = FakeRemote().on(r"docker version --format", "24.0.7\n")
    with pytest.raises(ProvisionError, match=r"24\.0\.7 is too old"):
        await st.docker(ctx_for(cfg_data, old))


async def test_docker_falls_back_to_ubuntu_packages(cfg_data: dict[str, Any]) -> None:
    r = (FakeRemote().on(r"docker compose version >/dev/null", 1).on(r"command -v dockerd", 1)
         .on(r"download\.docker\.com", 100).on(r"docker version --format", "26.1.3\n"))
    result = await st.docker(ctx_for(cfg_data, r))
    assert "fallback" in result.detail and r.ran("docker.io docker-compose-v2")


# ---------------------------------------------------------------- files, images
async def test_deploy_files_idempotent_and_secret_kept(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    ctx = ctx_for(cfg_data, r)
    assert (await st.deploy_files(ctx)).status == "changed"
    env1 = r.files["/opt/selfmcp/.env"]
    assert b"POSTGRES_PASSWORD=" in env1
    assert b"selfmcp.test {" in r.files["/opt/selfmcp/caddy/Caddyfile"]
    assert "/opt/selfmcp/caddy/acme-root.pem" in r.files
    assert "/opt/selfmcp/compose.override.yaml" in r.files
    again = await st.deploy_files(ctx)
    assert again.status == "ok", again.detail
    assert r.files["/opt/selfmcp/.env"] == env1


async def test_deploy_files_copies_the_test_overlay(cfg_data: dict[str, Any],
                                                    tmp_path: Path) -> None:
    src = tmp_path / "overlay.yaml"
    src.write_bytes(b"services: {}\n")  # bytes: text mode writes CRLF on Windows
    r = FakeRemote()
    await st.deploy_files(ctx_for(cfg_data, r, overlay={"compose.yaml": src}))
    assert r.files["/opt/selfmcp/overlay/compose.yaml"] == b"services: {}\n"
    assert b"COMPOSE_FILE=" in r.files["/opt/selfmcp/.env"]


def _crlf_bundle(tmp_path: Path) -> Path:
    """The deploy bundle as a Windows checkout has it (git ``core.autocrlf=true``)."""
    out = tmp_path / "bundle"
    for src in BUNDLE.rglob("*"):
        if src.is_dir() or "images" in src.relative_to(BUNDLE).parts:
            continue
        dst = out / src.relative_to(BUNDLE)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    return out


async def test_deploy_files_never_ships_crlf(cfg_data: dict[str, Any], tmp_path: Path) -> None:
    """Windows laptop -> Linux host: a CRLF shebang or env value breaks the server."""
    bundle = _crlf_bundle(tmp_path)
    assert b"\r\n" in (bundle / "app-start.sh").read_bytes()
    overlay = tmp_path / "overlay.yaml"
    overlay.write_bytes(b"services: {}\r\n")
    pem = tmp_path / "root.pem"
    pem.write_bytes(cfg_data["acme_root"].read_bytes().replace(b"\n", b"\r\n"))
    r = FakeRemote()
    ctx = ctx_for(cfg_data, r, bundle_dir=bundle, overlay={"compose.yaml": overlay},
                  acme_root=pem)
    await st.deploy_files(ctx)
    deployed = {k: v for k, v in r.files.items() if k.startswith("/opt/selfmcp/")}
    assert {"/opt/selfmcp/app-start.sh", "/opt/selfmcp/compose.yaml",
            "/opt/selfmcp/caddy/Caddyfile", "/opt/selfmcp/caddy/acme-root.pem",
            "/opt/selfmcp/overlay/compose.yaml", "/opt/selfmcp/.env"} <= set(deployed)
    assert [k for k, v in deployed.items() if b"\r" in v] == []
    assert r.files["/opt/selfmcp/app-start.sh"] == st.unix_text(
        (BUNDLE / "app-start.sh").read_bytes())
    # Same bytes as from an LF checkout, so a second run from either OS changes nothing.
    again = await st.deploy_files(ctx_for(cfg_data, r, overlay={"compose.yaml": overlay},
                                          acme_root=pem))
    assert again.status == "ok", again.detail


async def test_host_files_never_ship_crlf(cfg_data: dict[str, Any], tmp_path: Path) -> None:
    ctx = ctx_for(cfg_data, FakeRemote(), bundle_dir=_crlf_bundle(tmp_path))
    for rel in ("host/00-selfmcp.conf", "host/selfmcp-docker-user.sh", "docker-user.rules",
                "host/selfmcp-runner-fw.sh", "host/selfmcp-runner-fw.service"):
        assert b"\r" not in ctx.bundle(rel), rel


def test_unix_text_only_touches_line_endings() -> None:
    assert st.unix_text(b"a\r\nb\n\r\nc") == b"a\nb\n\nc"
    assert st.unix_text(b"plain\n") == b"plain\n"
    assert st.unix_text(b"") == b""


async def test_deploy_files_removes_stale_override(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote()
    await st.deploy_files(ctx_for(cfg_data, r, extra_hosts={}))
    assert "/opt/selfmcp/compose.override.yaml" not in r.files
    assert r.ran("rm -f /opt/selfmcp/compose.override.yaml")  # `test -e` succeeded


async def test_images_upload_archive_once(cfg_data: dict[str, Any], tmp_path: Path) -> None:
    tar = tmp_path / "app.tar"
    tar.write_bytes(b"fake image archive")
    r = FakeRemote().on(r"docker image inspect 'selfmcp-app:dev'|docker image inspect "
                        r"selfmcp-app:dev >/dev/null 2>&1", 1)
    ctx = ctx_for(cfg_data, r, images={"app": {"ref": "selfmcp-app:dev", "archive": tar}})
    first = await st.images(ctx)
    assert first.status == "changed" and "loaded app" in first.detail
    assert r.uploads and r.ran("docker load -q -i")
    assert r.files["/opt/selfmcp/images/app.sha256"].decode().strip() == \
        hashlib.sha256(b"fake image archive").hexdigest()
    r.rules.clear()  # image now present
    second = await st.images(ctx)
    assert second.status == "ok"
    assert len(r.uploads) == 1


async def test_images_pull_when_missing(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"docker image inspect .*pgvector", 1)
    result = await st.images(ctx_for(cfg_data, r))
    assert result.detail == "pulled postgres"
    assert r.ran("docker pull -q pgvector/pgvector")


# ---------------------------------------------------------------- validate, up, health
async def test_validate_reports_caddy_errors(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"caddy validate", res("x", 1, err="Error: adapting config"))
    with pytest.raises(ProvisionError, match="Caddyfile is invalid"):
        await st.validate(ctx_for(cfg_data, r))
    assert r.ran("docker compose config -q")
    assert r.ran("--network none")


async def test_compose_up_and_healthz(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"up -d", " Container selfmcp-app-1  Running\n").on(
        r"ps --format json",
        '{"Service":"app","State":"running"}\n{"Service":"caddy","State":"running"}\n')
    ctx = ctx_for(cfg_data, r)
    assert (await st.compose_up(ctx)).status == "ok"
    assert (await st.healthz(ctx)).status == "ok"
    assert (await st.stack_running(ctx)).status == "ok"
    r.on(r"ps --format json", '{"Service":"worker","State":"restarting"}\n')
    with pytest.raises(ProvisionError, match="worker"):
        await st.stack_running(ctx, budget=0)
    r.on(r"ps --format json", '{"Service":"vaultd","State":"running","Health":"starting"}\n')
    with pytest.raises(ProvisionError, match="vaultd"):
        await st.stack_running(ctx, budget=0)


async def test_owner_bootstrap_unavailable_then_once(cfg_data: dict[str, Any]) -> None:
    r = FakeRemote().on(r"test -f /opt/selfmcp/.owner-bootstrap-done", 1).on(
        r"bootstrap --help", 1)
    ctx = ctx_for(cfg_data, r)
    assert (await st.owner_bootstrap(ctx)).status == "unavailable"
    r.on(r"bootstrap --help", 0)
    assert (await st.owner_bootstrap(ctx)).status == "changed"
    r.on(r"test -f /opt/selfmcp/.owner-bootstrap-done", 0)
    assert (await st.owner_bootstrap(ctx)).status == "ok"


async def test_firewall_rules(cfg_data: dict[str, Any]) -> None:
    states = iter(["Status: inactive\n", "Status: active\n22/tcp ALLOW\n",
                   "Status: active\n22/tcp ALLOW\n", "Status: active\n22/tcp ALLOW\n"])
    r = sshd_remote().on(r"ufw status verbose", lambda c: res(c, 0, next(states)))
    reconnects: list[int] = []

    async def reconnect() -> None:
        reconnects.append(1)

    ctx = ctx_for(cfg_data, r)
    assert (await st.firewall(ctx, reconnect)).status == "changed"
    assert r.ran("ufw allow 22/tcp") and r.ran("ufw --force enable")
    assert reconnects == [1]                       # key login proven after enabling
    assert r.files["/usr/local/sbin/selfmcp-docker-user"].startswith(b"#!/bin/sh")
    assert (await st.firewall(ctx, reconnect)).status == "ok"
    assert reconnects == [1]                       # already active: no enable, no proof


async def test_firewall_allows_the_real_sshd_ports(cfg_data: dict[str, Any]) -> None:
    r = sshd_remote(effective=HARDENED.replace("port 22\n", "port 2200\nport 2201\n")).on(
        r"ufw status verbose", "Status: inactive\n")
    detail = (await st.firewall(ctx_for(cfg_data, r), _noop)).detail
    allows = [c for c in r.commands if c.startswith("ufw allow")]
    assert allows[:2] == ["ufw allow 2200/tcp >/dev/null", "ufw allow 2201/tcp >/dev/null"]
    assert not r.ran("ufw allow 22/tcp")
    assert "2200,2201" in detail
    # enable only after every ssh port is allowed
    enable = r.commands.index("ufw --force enable >/dev/null")
    assert enable > r.commands.index("ufw allow 2201/tcp >/dev/null")


async def test_firewall_rolls_back_when_key_login_breaks(cfg_data: dict[str, Any]) -> None:
    r = sshd_remote().on(r"ufw status verbose", "Status: inactive\n")

    async def broken() -> None:
        raise OSError("connection timed out")

    with pytest.raises(ProvisionError, match="ufw disabled again"):
        await st.firewall(ctx_for(cfg_data, r), broken)
    assert r.ran("ufw --force disable")


async def test_firewall_refuses_without_sshd_port(cfg_data: dict[str, Any]) -> None:
    r = sshd_remote(effective="passwordauthentication no\n")
    with pytest.raises(ProvisionError, match="sshd port"):
        await st.firewall(ctx_for(cfg_data, r), _noop)
    assert not r.ran("ufw --force enable")


def test_overlay_binary_files_are_copied_byte_for_byte() -> None:
    """A source archive or keystore in the overlay may contain CR LF pairs by chance."""
    import gzip

    packed = gzip.compress(b"a\r\nb" * 50) + b"\r\n\x00\xff\r\n"
    assert st.overlay_bytes(packed) == packed
    assert st.overlay_bytes(b"\xff\xfe\r\n") == b"\xff\xfe\r\n"
    assert st.overlay_bytes(b"services:\r\n  app: {}\r\n") == b"services:\n  app: {}\n"

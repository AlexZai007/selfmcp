"""Run the provisioning steps in order over SSH (ARCHITECTURE §13.4).

Login order: installer key as the admin user (every run after the first); if that is
refused, the password as the initial user (root), which creates the admin user and
installs the key, then reconnects with the key. Nothing else uses the password. The
hardening check sends no credential: it asks the running sshd which auth methods it
offers the admin user and a random non-existent user.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable

from selfmcp_core import __version__
from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision.config import ProvisionConfig
from selfmcp_installer.provision.report import NeedsUser, ProvisionReport, StepResult
from selfmcp_installer.ssh import (
    AuthFailed,
    KnownHosts,
    SSHSession,
    connect,
    ensure_keypair,
    password_login_rejected,
    public_key_line,
)


async def _tcp_probe(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


async def _timed(report: ProvisionReport, coro: Awaitable[StepResult]) -> StepResult:
    t0 = time.monotonic()
    result = await coro
    result.seconds = round(time.monotonic() - t0, 2)
    report.add(result)
    return result


async def provision(cfg: ProvisionConfig, *,
                    port_probe: Callable[[int], Awaitable[bool]] | None = None,
                    ) -> ProvisionReport:
    t0 = time.monotonic()
    known = KnownHosts(cfg.known_hosts_path)
    if cfg.reset_host_key:
        known.forget(cfg.host, cfg.port)
    key = ensure_keypair(cfg.key_path)
    pubkey = public_key_line(key)
    report = ProvisionReport(env=cfg.env)

    async def key_session() -> SSHSession:
        return await connect(cfg.host, cfg.port, cfg.admin_user, known_hosts=known,
                             client_key=key)

    async def reconnect() -> None:
        async with await key_session() as fresh:
            await fresh.run("true")

    async def password_rejected() -> bool:
        users = (cfg.admin_user, "selfmcp-probe-" + secrets.token_hex(4))
        for user in users:
            if not await password_login_rejected(cfg.host, cfg.port, user, known_hosts=known):
                return False
        return True

    async def probe(port: int) -> bool:
        return await _tcp_probe(cfg.host, port)

    preflight_done = False
    first_seen = False
    try:
        session = await key_session()
        report.login = f"key as {cfg.admin_user}"
    except AuthFailed:
        if cfg.password is None:
            raise NeedsUser("the server does not accept the installer key yet; "
                            "provide the SSH password for the first login") from None
        async with await connect(cfg.host, cfg.port, cfg.user, known_hosts=known,
                                 password=cfg.password.get_secret_value()) as first:
            first_seen = first.host_key_first_seen
            ctx = st.StepContext(cfg, first, await st.detect_container(first))
            await _timed(report, st.preflight(ctx))
            await _timed(report, st.admin_user(ctx, pubkey))
            preflight_done = True
        session = await key_session()
        report.login = f"password as {cfg.user}, then key as {cfg.admin_user}"

    async with session:
        report.host_fingerprint = session.host_fingerprint
        report.host_key_first_seen = first_seen or session.host_key_first_seen
        ctx = st.StepContext(cfg, session, await st.detect_container(session))
        if not preflight_done:
            await _timed(report, st.preflight(ctx))
            await _timed(report, st.admin_user(ctx, pubkey))
        await _timed(report, st.wait_apt(ctx))
        await _timed(report, st.base_packages(ctx))
        await _timed(report, st.docker(ctx))
        await _timed(report, st.swapfile(ctx))
        await _timed(report, st.ntp(ctx))
        await _timed(report, st.reboot(ctx))
        await _timed(report, st.sshd_hardening(ctx, reconnect, password_rejected))
        await _timed(report, st.firewall(ctx, reconnect))
        await _timed(report, st.provider_probe(ctx, port_probe or probe))
        await _timed(report, st.deploy_files(ctx))
        await _timed(report, st.images(ctx))
        await _timed(report, st.validate(ctx))
        await _timed(report, st.compose_up(ctx))
        await _timed(report, st.healthz(ctx))
        await _timed(report, st.owner_bootstrap(ctx))
        await _timed(report, st.write_state(ctx, report.steps, __version__))
    report.seconds = round(time.monotonic() - t0, 2)
    return report

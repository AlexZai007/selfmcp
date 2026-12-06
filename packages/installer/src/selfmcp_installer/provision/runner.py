"""Run the provisioning steps in order over SSH (ARCHITECTURE §13.4).

Login order: installer key as the admin user (every run after the first); if that is
refused, the password as the initial user (root), which creates the admin user and
installs the key, then reconnects with the key. Nothing else uses the password. The
hardening check sends no credential: it asks the running sshd which auth methods it
offers the admin user and a random non-existent user.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import ssl
import time
from collections.abc import Awaitable, Mapping
from typing import Any

from selfmcp_core import __version__
from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision import tls as tl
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

log = logging.getLogger("selfmcp_installer.provision")


async def laptop_probe(host: str, port: int, banner: bytes | None, *,
                       budget: float = 5.0) -> bool:
    """Reachability from this computer (ARCH §13.4, O11). ``banner``: the throwaway
    responder must send exactly it. Without one, port 443 must answer a TLS handshake
    (any certificate, even an alert) and any other port must answer HTTP. A connection
    that is accepted and closed (a NAT or port proxy with nothing behind it) is a no."""
    try:
        if banner is not None:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port),
                                                    timeout=budget)
            try:
                got = await asyncio.wait_for(reader.readexactly(len(banner)), timeout=budget)
            finally:
                writer.close()
            return got == banner
        if port == 443:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port, ssl=ctx), timeout=budget)
            except ssl.SSLEOFError:
                return False
            except ssl.SSLError:
                return True  # a TLS alert is a TLS server answering
            writer.close()
            return True
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port),
                                                timeout=budget)
        try:
            writer.write(b"HEAD / HTTP/1.0\r\nHost: probe\r\n\r\n")
            await writer.drain()
            got = await asyncio.wait_for(reader.read(5), timeout=budget)
        finally:
            writer.close()
        return got == b"HTTP/"
    except (OSError, TimeoutError, asyncio.IncompleteReadError):
        return False


async def _timed(report: ProvisionReport, coro: Awaitable[StepResult]) -> StepResult:
    t0 = time.monotonic()
    result = await coro
    result.seconds = round(time.monotonic() - t0, 2)
    report.add(result)
    return result


async def provision(cfg: ProvisionConfig, *, port_probe: st.PortProbe | None = None,
                    resolve: tl.Resolver | None = None,
                    server_copy: Mapping[str, Any] | None = None) -> ProvisionReport:
    """Provision ``cfg.host`` end to end (idempotent). ``server_copy``: the installer
    state's server copy (``InstallState.server_copy()``) stored as
    ``<deploy_dir>/install-state.json``; ``resolve`` and ``port_probe`` replace DNS and the
    laptop probe (tests)."""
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

    async def probe(port: int, banner: bytes | None) -> bool:
        return await laptop_probe(cfg.host, cfg.probe_port_map.get(port, port), banner)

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
        await _timed(report, st.unattended_upgrades(ctx))
        await _timed(report, st.docker(ctx))
        await _timed(report, st.swapfile(ctx))
        await _timed(report, st.ntp(ctx))
        await _timed(report, st.reboot(ctx))
        await _timed(report, st.sshd_hardening(ctx, reconnect, password_rejected))
        await _timed(report, st.firewall(ctx, reconnect))
        await _timed(report, st.fail2ban(ctx))
        await _timed(report, st.provider_probe(ctx, port_probe or probe))
        for note in await st.hostname_prepare(ctx, resolve or tl.resolver_for(cfg)):
            log.warning("hostname: %s", note)
            report.notes.append(note)
        await _timed(report, st.deploy_files(ctx))
        await _timed(report, st.images(ctx))
        await _timed(report, st.validate(ctx))
        await _timed(report, st.compose_up(ctx))
        await _timed(report, st.healthz(ctx))
        await _timed(report, st.hostname_tls(ctx))
        await _timed(report, st.vault_db_role(ctx))
        await _timed(report, st.stack_running(ctx))
        await _timed(report, st.updater_init(ctx))
        await _timed(report, st.owner_bootstrap(ctx))
        await _timed(report, st.backup_job(ctx))
        report.url = ctx.public_url
        if ctx.hostname is not None:
            report.hostname_kind = ctx.hostname.kind or ""
        await _timed(report, st.write_state(
            ctx, report.steps, __version__,
            dict(server_copy) if server_copy is not None else None))
    report.seconds = round(time.monotonic() - t0, 2)
    return report

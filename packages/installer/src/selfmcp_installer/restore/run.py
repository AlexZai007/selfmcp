"""Provision a fresh server, then restore onto it (``selfmcp-install restore``)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from selfmcp_installer.provision.config import ProvisionConfig
from selfmcp_installer.restore.flow import HostRestore, RestoreReport, RestoreRequest


async def restore_host(cfg: ProvisionConfig, req: RestoreRequest, *,
                       log: Callable[[str], None] = print,
                       provision_kwargs: dict[str, Any] | None = None) -> RestoreReport:
    from selfmcp_installer.provision.runner import provision
    from selfmcp_installer.ssh import KnownHosts, connect, ensure_keypair

    req.check()
    log("RUNNING: restore provision (a fresh SelfMCP first, like a new install)")
    await provision(cfg, **(provision_kwargs or {}))
    key = ensure_keypair(cfg.key_path)
    async with await connect(cfg.host, cfg.port, cfg.admin_user,
                             known_hosts=KnownHosts(cfg.known_hosts_path),
                             client_key=key) as remote:
        return await HostRestore(remote, req, deploy_dir=cfg.deploy_dir, log=log).run()

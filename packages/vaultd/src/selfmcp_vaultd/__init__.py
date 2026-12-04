"""SelfMCP vault daemon (PLAN M3 WS-Vault): the only process that holds vault keys.

``selfmcp-vaultd`` runs the daemon; ``selfmcp-vaultd healthcheck`` asks a running one for
its status (exit 0 when it answers); ``selfmcp-vaultd db-role`` gives the ``vault_*`` tables
to vaultd's own database role. The RPC contract is ``selfmcp_core.contracts.vault``.
"""

from __future__ import annotations

__version__ = "0.1.0.dev0"


def main(argv: list[str] | None = None) -> None:
    import asyncio
    import logging
    import os
    import sys

    from selfmcp_vaultd.settings import (
        Settings,
        SettingsError,
        load_server_key,
        store_server_key,
    )

    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["healthcheck"]:
        from selfmcp_core.contracts.vault import SOCKET_PATH
        from selfmcp_vaultd.client import VaultdClient

        async def probe() -> int:
            client = VaultdClient(os.environ.get("SELFMCP_VAULTD_SOCKET", SOCKET_PATH),
                                  timeout=3)
            try:
                return 0 if (await client.status()).service_ready else 1
            except Exception:
                return 1
            finally:
                await client.close()

        raise SystemExit(asyncio.run(probe()))

    if args[:1] == ["db-role"]:
        from selfmcp_vaultd import dbrole

        try:
            raise SystemExit(dbrole.main(dict(os.environ)))
        except dbrole.DbRoleError as e:
            raise SystemExit(f"selfmcp-vaultd: {e}") from e

    logging.basicConfig(level=os.environ.get("SELFMCP_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log = logging.getLogger("selfmcp_vaultd")
    from selfmcp_vaultd.engine import Engine
    from selfmcp_vaultd.hardening import harden
    from selfmcp_vaultd.server import VaultServer, role_by_uid
    from selfmcp_vaultd.store import PgStore

    try:
        s = Settings.from_env()
        log.info("hardening: %s", harden())  # before any key is read
        key = load_server_key(s.server_key_file)
    except SettingsError as e:
        raise SystemExit(f"selfmcp-vaultd: {e}") from e

    async def run() -> None:
        import signal

        from selfmcp_vaultd.store import StoreError

        store, engine = PgStore(s.database_url, schema=s.schema), None
        for _ in range(60):  # the database may still be starting
            try:
                engine = Engine(store, key, kdf=s.kdf, rp=s.rp,
                                key_writer=lambda k: log.info(
                                    "server.key restored; previous kept as %s",
                                    store_server_key(s.server_key_file, k)))
                break
            except StoreError:
                await asyncio.sleep(1)
        if engine is None:
            raise SystemExit("selfmcp-vaultd: database is not reachable")
        try:
            from selfmcp_vaultd.dbrole import access_report

            access = access_report(s.database_url, schema=s.schema,
                                   admin_roles=s.admin_roles)
            (log.info if access["exclusive"] else log.warning)("storage: %s", access)
        except Exception:  # a report, never a reason not to start
            log.warning("storage: could not check who can read the vault tables")
        server = VaultServer(engine, s.socket_path,
                             role_by_uid(s.peers, health_uid=os.getuid()), mode=s.socket_mode,
                             tick_s=s.tick_s)
        await server.start()
        log.info("listening on %s, roles for uids %s", s.socket_path, sorted(s.peers))
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        try:
            await stop.wait()
        finally:
            await server.stop()
            engine.close()  # zero the keys

    asyncio.run(run())

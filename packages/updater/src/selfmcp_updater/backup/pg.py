"""``PgDumper`` over ``pg_dump`` / ``pg_restore`` (ADR 0078).

The connection URL is split into ``PG*`` environment variables of the child process: the
password never appears on a command line. The dump is ``-Fc`` (custom format) as the
database owner, so the vault tables and every role's rows are in it (a backup restores the
same server, unlike an export).

Restore never cleans objects in place (``--clean`` cannot drop the inherited keys of a
partitioned table such as ``tool_call``, ADR 0079): the dump is loaded into a new database
``<db>_restore_<time>`` (``--no-owner --no-privileges --single-transaction
--exit-on-error``), then the databases swap names: the existing one is kept as
``<db>_pre_restore_<time>`` (nothing is deleted) and the restored one takes its name.
Every other service is stopped by then. Ownership and grants are set again afterwards by
the ``migrate`` one-shot (app role) and ``selfmcp-vaultd db-role`` (vault tables).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from selfmcp_core.scrub import scrub


class PgError(RuntimeError):
    pass


DB_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")


def pg_env(url: str) -> dict[str, str]:
    u = urlsplit(url)
    if u.scheme not in ("postgresql", "postgres", "postgresql+psycopg"):
        raise PgError("not a postgresql:// URL")
    env = {"PGHOST": u.hostname or "localhost", "PGPORT": str(u.port or 5432),
           "PGDATABASE": unquote(u.path.lstrip("/")) or "postgres",
           "PGUSER": unquote(u.username or "postgres"), "PGCONNECT_TIMEOUT": "10"}
    if u.password:
        env["PGPASSWORD"] = unquote(u.password)
    return env


class PgDumpCli:
    def __init__(self, url: str, *, bin_dir: str | None = None,
                 timeout: float = 3600) -> None:
        self._env = pg_env(url)
        self.bin_dir, self.timeout = bin_dir, timeout

    def _bin(self, name: str) -> str:
        return str(Path(self.bin_dir) / name) if self.bin_dir else name

    async def _run(self, *argv: str, database: str | None = None) -> None:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **self._env}
        if database is not None:
            env["PGDATABASE"] = database
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), self.timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise PgError(f"{Path(argv[0]).name} timed out") from None
        if proc.returncode != 0:
            raise PgError(f"{Path(argv[0]).name} exited {proc.returncode}: "
                          f"{scrub(err.decode(errors='replace').strip())[-400:]}")

    async def dump(self, out_path: str) -> int:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".partial")
        await self._run(self._bin("pg_dump"), "-Fc", "--no-password", "-f", str(tmp))
        os.chmod(tmp, 0o600)
        os.replace(tmp, out)
        return out.stat().st_size  # noqa: ASYNC240 - one stat after the dump

    async def _sql(self, sql: str) -> None:
        """One statement on the maintenance database (``postgres``)."""
        await self._run(self._bin("psql"), "--no-password", "-v", "ON_ERROR_STOP=1",
                        "-qAtc", sql, database="postgres")

    async def restore(self, dump_path: str) -> str:
        """Load the dump into a new database and swap names. Returns the name the previous
        database is kept under."""
        db = self._env["PGDATABASE"]
        if not DB_NAME.match(db):
            raise PgError("unexpected database name")
        stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime())
        new, old = f"{db}_restore_{stamp}", f"{db}_pre_restore_{stamp}"
        await self._sql(f'CREATE DATABASE "{new}"')
        await self._run(self._bin("pg_restore"), "--no-owner", "--no-privileges",
                        "--single-transaction", "--exit-on-error", "--no-password",
                        "-d", new, dump_path, database=new)
        # db matches DB_NAME (checked above): no quote can reach the statement
        await self._sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "  # noqa: S608
                        f"WHERE datname = '{db}' AND pid <> pg_backend_pid()")
        await self._sql(f'ALTER DATABASE "{db}" RENAME TO "{old}"')
        await self._sql(f'ALTER DATABASE "{new}" RENAME TO "{db}"')
        return old

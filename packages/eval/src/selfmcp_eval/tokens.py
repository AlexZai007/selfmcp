"""Static tokens for eval runs, each bound to a unique ``eval_run_id`` (ARCH §5.2, §17.4).

Sources:
- ``cli``: ``selfmcp token create --label --mode --family --expires <ttl> --eval-run-id``
  (WS2; the default, keeps token format and hashing owned by the auth module); the
  connection id printed on stderr is kept so ``selfmcp token revoke <id>`` can end it;
- ``db``: insert ``client_connection`` + ``token`` rows directly (SHA-256 of the token, as
  ARCH §5.2 states), for hubs where the CLI is not on PATH but the DB is reachable;
- ``env``: one pre-made token from ``SELFMCP_EVAL_TOKEN``; attribution of ``tool_call`` rows
  then falls back to that token's own ``eval_run_id`` and is only correct for serial runs.

Every minted token lives only for the run timeout plus a margin (``ttl_s``) and is revoked
by the harness right after its case (``revoke``), so no usable eval token outlives a run.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import shlex
import uuid
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

_TOKEN_RE = re.compile(r"\bsmcp_[A-Za-z0-9]+_[A-Za-z0-9_\-]{16,}")
_CONN_RE = re.compile(r"\bconnection ([0-9a-fA-F-]{36})\b")
TTL_MARGIN_S = 600


class TokenError(RuntimeError):
    pass


class TokenMinter(Protocol):
    async def mint(self, *, label: str, family: str, mode: str, eval_run_id: str,
                   resource: str, ttl_s: int = 86400) -> str: ...

    async def revoke(self, token: str) -> bool: ...


def parse_connection_id(text: str) -> str | None:
    m = _CONN_RE.search(text)
    return m.group(1) if m else None


def parse_token_output(text: str) -> str:
    m = _TOKEN_RE.search(text)
    if m:
        return m.group(0)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if lines and " " not in lines[-1] and len(lines[-1]) >= 20:
        return lines[-1]
    raise TokenError("could not find a token in 'selfmcp token create' output")


class CliTokenMinter:
    def __init__(self, command: str = "selfmcp") -> None:
        self.command = shlex.split(command)
        self._connections: dict[str, str] = {}  # token -> connection id

    def argv(self, *, label: str, mode: str, eval_run_id: str, family: str = "other",
             ttl_s: int = 86400) -> list[str]:
        return [*self.command, "token", "create", "--label", label, "--mode", mode,
                "--family", family, "--expires", f"{max(60, int(ttl_s))}s",
                "--eval-run-id", eval_run_id]

    async def mint(self, *, label: str, family: str, mode: str, eval_run_id: str,
                   resource: str, ttl_s: int = 86400) -> str:
        argv = self.argv(label=label, mode=mode, eval_run_id=eval_run_id, family=family,
                         ttl_s=ttl_s)
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise TokenError(f"token create failed ({proc.returncode}): "
                             f"{err.decode(errors='replace')[-300:]}")
        token = parse_token_output(out.decode(errors="replace"))
        conn = parse_connection_id(err.decode(errors="replace"))
        if conn:
            self._connections[token] = conn
        return token

    async def revoke(self, token: str) -> bool:
        conn = self._connections.pop(token, None)
        if conn is None:
            return False
        proc = await asyncio.create_subprocess_exec(
            *self.command, "token", "revoke", conn,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return await proc.wait() == 0


def _full_scopes() -> list[str]:
    """The auth module's "full" preset when installed; M1 treats "mcp" as everything."""
    try:
        from selfmcp_server.auth.scopes import PRESETS

        return sorted(PRESETS["full"])
    except Exception:
        return ["mcp"]


class DbTokenMinter:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self._connections: dict[str, uuid.UUID] = {}

    async def mint(self, *, label: str, family: str, mode: str, eval_run_id: str,
                   resource: str, ttl_s: int = 86400) -> str:
        from sqlalchemy import insert

        from selfmcp_core.db.models.auth import ClientConnection, Token

        token = "smcp_st_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).digest()
        async with self.engine.begin() as conn:
            conn_id = (await conn.execute(
                insert(ClientConnection).values(
                    label=label, family=family, mode=mode, scopes=_full_scopes(),
                    interactive=False, eval_run_id=eval_run_id,
                ).returning(ClientConnection.id))).scalar_one()
            await conn.execute(insert(Token).values(
                hash=digest, kind="static", client_connection_id=conn_id, resource=resource,
                scopes=_full_scopes(),
                expires_at=datetime.now(UTC) + timedelta(seconds=ttl_s)))
        self._connections[token] = conn_id
        return token

    async def revoke(self, token: str) -> bool:
        from sqlalchemy import update

        from selfmcp_core.db.models.auth import ClientConnection, Token

        conn_id = self._connections.pop(token, None)
        if conn_id is None:
            return False
        now = datetime.now(UTC)
        async with self.engine.begin() as conn:
            await conn.execute(update(ClientConnection).where(
                ClientConnection.id == conn_id).values(revoked_at=now))
            await conn.execute(update(Token).where(
                Token.client_connection_id == conn_id, Token.revoked_at.is_(None))
                .values(revoked_at=now))
        return True


class EnvTokenMinter:
    def __init__(self, var: str = "SELFMCP_EVAL_TOKEN") -> None:
        self.var = var

    async def mint(self, *, label: str, family: str, mode: str, eval_run_id: str,
                   resource: str, ttl_s: int = 86400) -> str:
        value = os.environ.get(self.var)
        if not value:
            raise TokenError(f"{self.var} is not set")
        return value

    async def revoke(self, token: str) -> bool:
        return False  # owned by the user, not by the harness

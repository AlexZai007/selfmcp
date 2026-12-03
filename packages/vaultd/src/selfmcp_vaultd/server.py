"""vaultd transport: Unix socket, one JSON object per line, role from the peer's uid.

The role is read from the kernel (``SO_PEERCRED`` on Linux, ``LOCAL_PEERCRED`` on macOS for
development) once per connection. Nothing in a message can change it; a uid that maps to no
role is disconnected before a single byte is read.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import struct
import sys
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from selfmcp_core.contracts.vault import (
    MAX_MESSAGE_BYTES,
    RPC_VERSION,
    VaultError,
    VaultForbidden,
    VaultInvalidParams,
    error_code,
    error_response,
)
from selfmcp_vaultd.engine import Engine

log = logging.getLogger("selfmcp_vaultd.server")
PeerRole = Callable[[socket.socket], str | None]


def peer_uid(sock: socket.socket) -> int | None:
    """uid of the process at the other end, from the kernel."""
    try:
        if sys.platform.startswith("linux"):
            raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return int(struct.unpack("3i", raw)[1])
        if sys.platform == "darwin":  # struct xucred: version, uid, ngroups, groups[16]
            raw = sock.getsockopt(0, 0x001, 76)
            return int(struct.unpack_from("II", raw)[1])
    except OSError:
        return None
    return None


HEALTH_ROLE = "health"  # the container's own health probe: ``status`` and nothing else


def role_by_uid(peers: Mapping[int, str], *, health_uid: int | None = None) -> PeerRole:
    def resolve(sock: socket.socket) -> str | None:
        uid = peer_uid(sock)
        if uid is None:
            return None
        if uid in peers:
            return peers[uid]
        return HEALTH_ROLE if uid == health_uid else None

    return resolve


class VaultServer:
    def __init__(self, engine: Engine, path: str, peer_role: PeerRole, *,
                 mode: int = 0o660, tick_s: float = 30.0) -> None:
        self.engine, self.path, self.peer_role = engine, path, peer_role
        self.mode, self.tick_s = mode, tick_s
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-engine")
        self._server: asyncio.AbstractServer | None = None
        self._ticker: asyncio.Task[None] | None = None
        self._conns: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        old = os.umask(0o177)  # nobody connects between bind and chmod
        try:
            self._server = await asyncio.start_unix_server(
                self._serve, path=self.path, limit=MAX_MESSAGE_BYTES)
        finally:
            os.umask(old)
        os.chmod(self.path, self.mode)
        self._ticker = asyncio.create_task(self._tick())

    async def stop(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ticker
        if self._server is not None:
            self._server.close()
            for w in list(self._conns):
                w.close()
            await self._server.wait_closed()
        self._pool.shutdown(wait=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)

    async def serve_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()

    async def _tick(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(self.tick_s)
            try:
                await loop.run_in_executor(self._pool, self.engine.tick)
            except Exception:
                log.warning("relock tick failed")

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        role = self.peer_role(writer.get_extra_info("socket"))
        if role is None:
            log.warning("peer with an unknown uid disconnected")
            writer.close()
            return
        self._conns.add(writer)
        loop = asyncio.get_running_loop()
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:  # longer than MAX_MESSAGE_BYTES
                    await self._send(writer, error_response(
                        None, VaultInvalidParams("message too large")))
                    break
                if not line:
                    break
                if not line.strip():
                    continue
                reply = await loop.run_in_executor(self._pool, self._answer, role, line)
                await self._send(writer, reply)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._conns.discard(writer)
            writer.close()

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, obj: dict[str, Any]) -> None:
        writer.write(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
        await writer.drain()

    def _answer(self, role: str, line: bytes) -> dict[str, Any]:
        rid: Any = None
        method = "?"
        try:
            try:
                req = json.loads(line)
            except ValueError as e:
                raise VaultInvalidParams("not JSON") from e
            if not isinstance(req, dict):
                raise VaultInvalidParams("not an object")
            rid = req.get("id") if isinstance(req.get("id"), int | str) else None
            if req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str) \
                    or req.get("v", RPC_VERSION) != RPC_VERSION or rid is None:
                raise VaultInvalidParams("bad request")
            method = req["method"]
            if role == HEALTH_ROLE:
                if method != "status":
                    raise VaultForbidden("health probe may only ask for status")
                role = "orchestrator"  # the smallest role; ``status`` is open to all
            result = self.engine.handle(role, method, req.get("params") or {})
            log.debug("rpc method=%s role=%s ok", method, role)
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except Exception as exc:
            if error_code(exc) == "vault_error" and not isinstance(exc, VaultError):
                log.error("rpc method=%s role=%s failed: %s", method, role, type(exc).__name__)
            else:  # the code only: exception text may quote a parameter
                log.info("rpc method=%s role=%s -> %s", method, role, error_code(exc))
            return error_response(rid, exc)

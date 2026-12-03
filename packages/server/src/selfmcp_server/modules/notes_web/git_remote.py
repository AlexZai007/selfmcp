"""Owner git remote ``/git/notes.git`` over git smart HTTP (ARCH §8.1; ADR 0050 #10, 0053).

``git http-backend`` (CGI) serves the notes repository. Credentials: a static token whose
scope set is exactly ``{git}``, sent as HTTP Basic password (what the Obsidian Git plugin
and plain ``git`` send; the user name is ignored) or as a bearer token. Anything else gets
401/403 before git runs. A push runs under the notes single-writer lock with:

* only ``refs/heads/main`` advertised (``transfer.hideRefs``);
* ``receive.denyCurrentBranch=updateInstead``: the server's working tree follows the push,
  and git refuses it if the tree is not clean;
* deletes and non-fast-forwards refused by git itself and again by the pre-receive check;
* ``receive.fsckObjects`` and ``receive.maxInputSize`` (50 MiB);
* ``core.hooksPath`` pointing at a server-owned folder holding only ``pre-receive``.

After an accepted push the search index is rebuilt.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import shlex
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from selfmcp_core.contracts import Principal
from selfmcp_core.contracts.notes_git import ALLOWED_REF, GIT_PATH, GIT_SCOPE, PUSH_MAX_BYTES

log = logging.getLogger(__name__)

SERVICES = ("git-upload-pack", "git-receive-pack")
REALM = 'Basic realm="SelfMCP notes", charset="UTF-8"'
MAX_UPLOAD_REQUEST = 4 * 1024 * 1024  # a fetch negotiation, not data
CLONE_SLOTS = 2

Verify = Callable[[str], Awaitable[Principal | None]]


def hook_script(python: str = sys.executable) -> str:
    return ("#!/bin/sh\n"
            "# SelfMCP pre-receive for /git/notes.git (generated; do not edit)\n"
            f"exec {shlex.quote(python)} -m selfmcp_server.modules.notes_web.hook\n")


def install_hooks(folder: Path, python: str = sys.executable) -> Path:
    """Server-owned hooks folder (outside the notes tree) with only ``pre-receive``."""
    folder.mkdir(parents=True, exist_ok=True)
    hook = folder / "pre-receive"
    text = hook_script(python)
    if not hook.exists() or hook.read_text(encoding="utf-8") != text:
        tmp = folder / ".pre-receive.tmp"
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o755)  # noqa: S103 - git runs it; the content is ours
        os.replace(tmp, hook)
    for other in folder.iterdir():  # nothing else may run
        if other.name != "pre-receive" and other.is_file():
            other.unlink()
    return folder


def token_from(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    scheme, _, value = auth.partition(" ")
    value = value.strip()
    if scheme.lower() == "bearer" and value:
        return value
    if scheme.lower() == "basic" and value:
        try:
            raw = base64.b64decode(value, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        _, sep, password = raw.partition(":")
        return password if sep and password else None
    return None


def git_env(*, root: Path, hooks: Path, method: str, path_info: str, query: str,
            content_type: str, content_length: int | None, encoding: str,
            protocol: str, git_bin: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    config = [
        ("core.hooksPath", str(hooks)),
        ("safe.directory", str(root)),
        ("safe.directory", str(root / ".git")),
        ("http.receivepack", "true"),
        ("http.uploadpack", "true"),
        ("http.getanyfile", "false"),
        ("receive.denyCurrentBranch", "updateInstead"),
        ("receive.denyDeletes", "true"),
        ("receive.denyNonFastForwards", "true"),
        ("receive.fsckObjects", "true"),
        ("receive.maxInputSize", str(PUSH_MAX_BYTES)),
        ("receive.advertisePushOptions", "false"),
        ("transfer.hideRefs", "refs/"),
        ("transfer.hideRefs", f"!{ALLOWED_REF}"),
        ("uploadpack.allowAnySHA1InWant", "false"),
        ("core.symlinks", "false"),
        ("core.autocrlf", "false"),
    ]
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": str(len(config)),
        "GIT_PROJECT_ROOT": str(root / ".git"),
        "GIT_HTTP_EXPORT_ALL": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "REMOTE_USER": "owner",
        "REMOTE_ADDR": "127.0.0.1",
        "REQUEST_METHOD": method,
        "PATH_INFO": path_info,
        "QUERY_STRING": query,
        "CONTENT_TYPE": content_type,
        "SELFMCP_HOOK_GIT": git_bin,
        "LC_ALL": "C",
    })
    for i, (k, v) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    if content_length is not None:
        env["CONTENT_LENGTH"] = str(content_length)
    if encoding:
        env["HTTP_CONTENT_ENCODING"] = encoding
    if protocol:
        env["GIT_PROTOCOL"] = protocol
    return env


def _plain(status: int, text: str, **headers: str) -> Response:
    return Response(text + "\n", status_code=status, media_type="text/plain",
                    headers={"Cache-Control": "no-store", **headers})


class GitRemote:
    """ASGI app mounted at ``/git/notes.git``."""

    def __init__(self, *, root: Callable[[], Path], hooks: Path, verify: Verify,
                 lock: Callable[[], asyncio.Lock], after_push: Callable[[], Awaitable[Any]],
                 head: Callable[[], Awaitable[str | None]], git_bin: str = "git",
                 timeout_s: float = 300.0,
                 on_push: Callable[[str | None, str | None], Awaitable[Any]] | None = None,
                 ) -> None:
        self.root = root
        self.hooks = hooks
        self.verify = verify
        self.lock = lock
        self.after_push = after_push
        self.head = head
        self.on_push = on_push  # (before, after) under the lock: push log (ADR 0053 #10)
        self.git_bin = git_bin
        self.timeout_s = timeout_s
        self._clones = asyncio.Semaphore(CLONE_SLOTS)
        self._hooks_ready = False

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        response = await self.handle(request)
        await response(scope, receive, send)

    # ------------------------------------------------------------ request
    async def handle(self, request: Request) -> Response:
        sub = request.url.path
        mount = GIT_PATH
        sub = sub[len(mount):] if sub.startswith(mount) else request.scope.get("path", "")
        service = self._service(request.method, sub, request.query_params.get("service", ""))
        if service is None:
            return _plain(404, "not found (smart HTTP only)")
        token = token_from(request)
        if token is None:
            return _plain(401, "credentials required", **{"WWW-Authenticate": REALM})
        try:
            principal = await self.verify(token)
        except Exception:
            log.exception("git remote: token check failed")
            principal = None
        if principal is None:
            return _plain(401, "invalid credentials", **{"WWW-Authenticate": REALM})
        if not principal.is_owner or frozenset(principal.scopes) != {GIT_SCOPE}:
            return _plain(403, "this remote needs a notes git token (scope exactly 'git'); "
                          "create one on the server with: selfmcp notes-git token")
        if not self._hooks_ready:
            await asyncio.to_thread(install_hooks, self.hooks)
            self._hooks_ready = True
        if service == "git-receive-pack" and request.method == "POST":
            async with self.lock():
                before = await self.head()
                resp = await self._run(request, sub, service, buffer=True)
                after = await self.head()
                moved = after != before
                if moved and self.on_push is not None:
                    try:
                        await self.on_push(before, after)
                    except Exception:
                        log.exception("git remote: push log failed")
            if moved:
                try:
                    await self.after_push()
                except Exception:
                    log.exception("git remote: reindex after push failed")
            return resp
        async with self._clones:
            return await self._run(request, sub, service, buffer=True)

    @staticmethod
    def _service(method: str, sub: str, query_service: str) -> str | None:
        if method == "GET" and sub == "/info/refs" and query_service in SERVICES:
            return query_service
        if method == "POST" and sub.lstrip("/") in SERVICES:
            return sub.lstrip("/")
        return None

    async def _body(self, request: Request, limit: int) -> bytes | None:
        buf = bytearray()
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > limit:
                return None
        return bytes(buf)

    async def _run(self, request: Request, sub: str, service: str, *,
                   buffer: bool) -> Response:
        # The whole response is buffered: notes repositories are small (ADR 0053 #6).
        body = b""
        if request.method == "POST":
            limit = PUSH_MAX_BYTES + 1024 * 1024 if service == "git-receive-pack" \
                else MAX_UPLOAD_REQUEST
            got = await self._body(request, limit)
            if got is None:
                return _plain(413, "push too large (50 MiB at most)")
            body = got
        root = self.root()
        env = git_env(root=root, hooks=self.hooks, method=request.method, path_info=sub,
                      query=request.url.query, content_type=request.headers.get(
                          "content-type", ""),
                      content_length=len(body) if request.method == "POST" else None,
                      encoding=request.headers.get("content-encoding", ""),
                      protocol=request.headers.get("git-protocol", ""), git_bin=self.git_bin)
        proc = await asyncio.create_subprocess_exec(
            self.git_bin, "http-backend", cwd=root, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(body), self.timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            return _plain(504, "git timed out")
        if err.strip():
            log.info("git http-backend stderr", extra={"fields": {
                "event": "git_remote_stderr", "service": service,
                "bytes": len(err)}})
        return self._cgi_response(out)

    @staticmethod
    def _cgi_response(out: bytes) -> Response:
        head, sep, rest = out.partition(b"\r\n\r\n")
        if not sep:
            head, sep, rest = out.partition(b"\n\n")
        if not sep:
            return _plain(502, "git backend failed")
        status = 200
        headers: dict[str, str] = {}
        for line in head.decode("latin-1").splitlines():
            name, _, value = line.partition(":")
            name, value = name.strip(), value.strip()
            if name.lower() == "status":
                with contextlib.suppress(ValueError):
                    status = int(value.split()[0])
            elif name and name.lower() not in ("content-length", "transfer-encoding",
                                               "connection"):
                headers[name] = value
        headers.setdefault("Cache-Control", "no-cache, max-age=0, must-revalidate")
        headers["X-Content-Type-Options"] = "nosniff"

        async def stream() -> AsyncIterator[bytes]:
            yield rest

        return StreamingResponse(stream(), status_code=status, headers=headers)

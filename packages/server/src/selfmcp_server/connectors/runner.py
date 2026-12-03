"""Hub -> runner path (F7; ARCH §4.4, §4.7, §4.8; ADR 0032).

``RunnerOrchestrator`` adapts the WS-C2 ``OrchestratorAPI`` (HTTP client) and the bridge
socket client to the lifecycle ``Orchestrator`` port: install (manifest -> ``InstallSpec``,
wait, remember the artifact under its pin), start/stop/remove, reserved calls, plus the
MCP calls and the event long-poll of one instance. ``RunnerTools`` is the transport
``ToolProvider`` of a runner instance; ``ConnectorInstanceProvider`` wraps it.

Everything the bridge answers is untrusted: sizes are capped by ``BridgeClient``, shapes are
checked here, meaning is re-validated by the lifecycle (events, secret updates).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import itertools
import json
import logging
import os
import tarfile
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_core.contracts.dispatch import CallContext
from selfmcp_core.contracts.tools import ToolDef, ToolResult, ToolsChangedCallback
from selfmcp_core.contracts.types import RunMode
from selfmcp_core.scrub import default_scrubber

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
MAX_TOOLS = 500
MAX_SOURCE_BYTES = 20 * 1024 * 1024  # the orchestrator holds it base64 in memory (192m, ADR 0032)
SKIP_DIRS = frozenset({"__pycache__", ".venv", ".git", "node_modules", ".pytest_cache",
                       ".mypy_cache", ".ruff_cache", "tests"})


class RunnerError(ConnectorError):
    code = "runner_error"


class RunnerUnavailable(RunnerError):
    code = "unavailable"


# ------------------------------------------------------------------ ports (WS-C2 shapes)


class BridgeAPI(Protocol):
    """``selfmcp_orchestrator.bridge_client.BridgeClient``."""

    async def rpc(self, socket_rel: str, token: str, message: dict[str, Any],
                  timeout_s: float | None = None) -> Any: ...
    async def events(self, socket_rel: str, token: str, after: int = 0, wait_s: float = 20,
                     limit: int = 500) -> dict[str, Any]: ...
    async def secret_updates(self, socket_rel: str, token: str, after: int = 0,
                             wait_s: float = 0) -> dict[str, Any]: ...
    async def health(self, socket_rel: str, token: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RunRecord:
    """What a run needs from the lifecycle: the approved manifest, the effective config,
    the resolved secret slot values, the pinned artifact and the run mode."""

    manifest: Mapping[str, Any]
    config: Mapping[str, Any]
    secrets: Mapping[str, str]
    pin: str | None
    run_mode: RunMode


RecordSource = Callable[[str], Awaitable[RunRecord]]
SecretUpdateSink = Callable[[str, Any], Awaitable[Any]]


IDEMPOTENT_METHODS = frozenset({"initialize", "ping", "tools/list", "resources/list",
                                "resources/templates/list", "prompts/list"})


def _not_sent(exc: BaseException) -> bool:
    """True when the request cannot have reached the connector."""
    status = getattr(exc, "status", None)
    if status is not None:
        return status in (401, 503)  # token of an older child; child not running
    if isinstance(exc, FileNotFoundError | ConnectionRefusedError):
        return True
    try:
        import httpx
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)


# ------------------------------------------------------------------ artifacts


class ArtifactIndex:
    """pin -> artifact key / image, in one JSON file shared by the web and CLI processes
    (the install runs in whichever process approved it; the run in the web process)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, str | None]]:
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, pin: str) -> dict[str, str | None] | None:
        with self._lock:
            got = self._load().get(pin)
        return got if isinstance(got, dict) else None

    def put(self, pin: str, *, artifact: str | None, image: str | None) -> None:
        with self._lock:
            data = self._load()
            data[pin] = {"artifact": artifact, "image": image}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1, sort_keys=True), "utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)


class LocalSources:
    """``source.kind: local``: ``source.path`` names a directory or ``<path>.tar.gz`` under
    the server's sources directory (owner-uploaded; ``tools/pack_connector.py`` builds a
    self-contained one with vendored dependencies). Packed deterministically, so the same
    source always gives the same sha256 (= the pin)."""

    def __init__(self, root: Path | None) -> None:
        self.root = root

    def _resolve(self, rel: str) -> Path:
        if self.root is None:
            raise RunnerError("local sources need SELFMCP_CONNECTORS_SOURCES_DIR")
        root = self.root.resolve()
        for cand in (root / rel, root / f"{rel}.tar.gz"):
            real = cand.resolve()
            if real != root and root not in real.parents:
                raise RunnerError("local source path escapes the sources directory")
            if real.exists():
                return real
        raise RunnerError(f"local source {rel!r} is not on this server")

    def pack(self, rel: str) -> bytes:
        path = self._resolve(rel)
        data = path.read_bytes() if path.is_file() else pack_dir(path)
        if len(data) > MAX_SOURCE_BYTES:
            raise RunnerError("local source is larger than 20 MB")
        return data


def pack_dir(src: Path) -> bytes:
    """Deterministic tar.gz of a source folder (sorted, zero mtimes and owners)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for p in sorted(src.rglob("*")):
            rel = p.relative_to(src)
            if any(part in SKIP_DIRS for part in rel.parts) or p.is_symlink():
                continue
            if not p.is_file():
                continue
            info = tarfile.TarInfo(str(rel.as_posix()))
            info.size = p.stat().st_size
            info.mode = 0o644
            info.mtime = 0
            with p.open("rb") as fh:
                tar.addfile(info, fh)
    import gzip

    return gzip.compress(raw.getvalue(), mtime=0)


def _host(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    if not parts.hostname:
        return None
    return f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname


def install_spec(manifest: Mapping[str, Any], sources: LocalSources) -> dict[str, Any]:
    """Approved manifest -> ``InstallSpec`` body (validated again by the orchestrator)."""
    src = manifest.get("source") or {}
    kind = src.get("kind")
    cid = manifest["id"]
    scripts = bool(src.get("install_scripts"))
    if kind == "npm":
        return {"kind": "npm", "connector": cid, "identifier": src["identifier"],
                "version": src.get("version"), "registry_url": src.get("registry_base_url"),
                "allow_scripts": scripts,
                "hosts": [h for h in [_host(src.get("registry_base_url"))] if h]}
    if kind == "pypi":
        return {"kind": "pypi", "connector": cid, "identifier": src["identifier"],
                "version": src.get("version"), "index_url": src.get("registry_base_url"),
                "allow_scripts": scripts,
                "hosts": [h for h in [_host(src.get("registry_base_url"))] if h]}
    if kind == "git":
        build = src.get("build") or "python"
        if build == "dockerfile":
            raise RunnerError("Dockerfile builds arrive in M4")
        return {"kind": "git", "connector": cid, "url": src["url"], "commit": src.get("commit"),
                "build": build, "allow_scripts": scripts,
                "hosts": [h for h in [_host(src.get("url"))] if h]}
    if kind == "oci":
        ref = f"{src['image']}@{src['digest']}" if src.get("digest") else \
            f"{src['image']}:{src.get('version') or 'latest'}"
        return {"kind": "oci", "connector": cid, "image": ref}
    if kind == "local":
        build = src.get("build") or "python"
        if build == "dockerfile":
            raise RunnerError("Dockerfile builds arrive in M4")
        data = sources.pack(str(src["path"]))
        digest = hashlib.sha256(data).hexdigest()
        if src.get("sha256") and src["sha256"] != digest:
            raise RunnerError("local source differs from the approved sha256")
        return {"kind": "local", "connector": cid, "build": build, "allow_scripts": scripts,
                "source_b64": base64.b64encode(data).decode(), "source_sha256": digest}
    raise RunnerError(f"source kind {kind!r} does not run behind a runner")


def local_pin(manifest: Mapping[str, Any], sources: LocalSources) -> str | None:
    """The pin an install of a local source will report (``local:<sha256>``), known before
    the install: it is the observed origin digest of an uploaded source."""
    src = manifest.get("source") or {}
    if src.get("kind") != "local":
        return None
    return "local:" + hashlib.sha256(sources.pack(str(src["path"]))).hexdigest()


# ------------------------------------------------------------------ the adapter


@dataclass
class _Live:
    socket: str
    token: str
    initialized: bool = False


class RunnerOrchestrator:
    """Lifecycle ``Orchestrator`` port over the orchestrator HTTP API + bridge sockets."""

    def __init__(self, api: Any, bridge: BridgeAPI, *, records: RecordSource,
                 index: ArtifactIndex, sources: LocalSources,
                 install_timeout_s: float = 900.0, call_timeout_s: float = 120.0,
                 scrub: Callable[[str, str], None] | None = None,
                 ready_timeout_s: float = 20.0) -> None:
        self.api = api
        self.bridge = bridge
        self.records = records
        self.index = index
        self.sources = sources
        self.install_timeout_s = install_timeout_s
        self.call_timeout_s = call_timeout_s
        self.ready_timeout_s = ready_timeout_s
        self.scrub = scrub
        self.on_secret_update: SecretUpdateSink | None = None
        self._live: dict[str, _Live] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._ids = itertools.count(1)
        self._secret_cursor: dict[str, tuple[str, int]] = {}

    # ---- lifecycle port
    async def install(self, instance_id: str, manifest: Mapping[str, Any]) -> str:
        from selfmcp_orchestrator.models import InstallSpec

        spec = InstallSpec.model_validate(install_spec(manifest, self.sources))
        res = await self.api.install(spec)
        deadline = time.monotonic() + self.install_timeout_s
        while res.state in ("queued", "running"):
            if time.monotonic() > deadline:
                raise RunnerError("install did not finish in time")
            res = await self.api.install_status(res.id, wait_s=30)
        if res.state != "done" or not res.pin:
            msg = default_scrubber.scrub(str(res.error or "install failed"))[:500]
            raise RunnerError(f"install failed: {msg}")
        self.index.put(res.pin, artifact=res.artifact, image=res.image)
        return str(res.pin)

    async def run_spec(self, instance_id: str) -> Any:
        from selfmcp_orchestrator.mapping import MappingError, run_spec

        rec = await self.records(instance_id)
        art = self.index.get(rec.pin) if rec.pin else None
        if art is None:
            raise RunnerError("the approved artifact is not installed on this server "
                              "(selfmcp connector retry-install)")
        try:
            return run_spec(rec.manifest, instance=instance_id, artifact=art.get("artifact"),
                            image=art.get("image"), config=rec.config, secrets=rec.secrets)
        except (MappingError, ValueError) as exc:
            raise RunnerError(f"cannot build the run: {default_scrubber.scrub(str(exc))[:300]}"
                              ) from None

    async def _register_scrub(self, instance_id: str) -> None:
        rec = await self.records(instance_id)
        values = [v for v in rec.secrets.values() if v]
        for v in values:
            if self.scrub is not None:
                self.scrub(instance_id, v)
        with contextlib.suppress(Exception):
            await self.api.register_scrub(instance_id, values)

    async def start(self, instance_id: str, *, run_mode: RunMode) -> None:
        from selfmcp_orchestrator.client import OrchestratorError

        spec = await self.run_spec(instance_id)
        self._live.pop(instance_id, None)
        try:
            await self.api.start(spec)
        except OrchestratorError as exc:
            if exc.status != 409:
                raise
            await self.api.restart(spec)  # running with an older spec: stop, wait, start
        await self._register_scrub(instance_id)

    async def stop(self, instance_id: str) -> None:
        from selfmcp_orchestrator.client import OrchestratorError

        self._live.pop(instance_id, None)
        try:
            await self.api.stop(instance_id)
        except OrchestratorError as exc:
            if exc.status != 404:
                raise

    async def trash_volumes(self, instance_id: str) -> str | None:
        from selfmcp_orchestrator.client import OrchestratorError

        self._live.pop(instance_id, None)
        try:
            res = await self.api.remove(instance_id)
        except OrchestratorError as exc:
            if exc.status == 404:
                return None
            raise
        paths = [str(v.get("trash")) for v in res.volumes if v.get("trash")]
        if any(not v.get("verified") for v in res.volumes):
            raise RunnerError("volume copy to trash was not verified; nothing was removed")
        return ", ".join(paths) or None

    async def call_reserved(self, instance_id: str, tool: str,
                            arguments: Mapping[str, Any]) -> Any:
        result = await self.rpc(instance_id, "tools/call",
                                {"name": tool, "arguments": dict(arguments)})
        await self.drain_secret_updates(instance_id)
        if not isinstance(result, Mapping):
            raise RunnerError("bridge answered without a result")
        return result.get("structuredContent")

    # ---- running instance
    def _lock(self, instance_id: str) -> asyncio.Lock:
        return self._locks.setdefault(instance_id, asyncio.Lock())

    async def _ensure(self, instance_id: str) -> _Live:
        from selfmcp_orchestrator.client import OrchestratorError

        async with self._lock(instance_id):
            rec = await self.records(instance_id)
            if rec.run_mode == "service":
                st = await self._status(instance_id)
                if st is None or st.state != "running":
                    if st is not None and st.state in ("backoff", "starting", "stopping"):
                        raise RunnerUnavailable("the connector is restarting; try again soon")
                    await self.start(instance_id, run_mode="service")
                    st = await self._status(instance_id)
            else:
                spec = await self.run_spec(instance_id)
                try:
                    st = await self.api.ensure(spec)
                except OrchestratorError as exc:
                    if exc.status != 409:
                        raise
                    st = await self.api.restart(spec)  # new config or secrets since start
                    self._live.pop(instance_id, None)
                    await self._register_scrub(instance_id)
            if st is None or st.state != "running" or not st.socket or not st.app_token:
                raise RunnerUnavailable("the connector is not running")
            cur = self._live.get(instance_id)
            if cur is None or cur.token != st.app_token or cur.socket != st.socket:
                cur = _Live(socket=str(st.socket), token=str(st.app_token))
                self._live[instance_id] = cur
            if not cur.initialized:
                await self._wait_socket(cur)
                await self._initialize(cur)
            return cur

    async def _wait_socket(self, live: _Live) -> None:
        """A fresh runner reports ``running`` once its container started; the bridge socket
        appears a moment later (child spawn). Poll its health briefly."""
        deadline = time.monotonic() + self.ready_timeout_s
        delay = 0.05
        while True:
            try:
                await self.bridge.health(live.socket, live.token)
                return
            except Exception as exc:
                if time.monotonic() + delay > deadline:
                    raise RunnerUnavailable(
                        f"the connector did not come up ({type(exc).__name__})") from None
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)

    async def _status(self, instance_id: str) -> Any:
        from selfmcp_orchestrator.client import OrchestratorError

        try:
            return await self.api.status(instance_id)
        except OrchestratorError as exc:
            if exc.status == 404:
                return None
            raise

    async def _initialize(self, live: _Live) -> None:
        """Once per child process (bridge token): initialize -> initialized, as an SDK
        stdio server requires."""
        res = await self.bridge.rpc(live.socket, live.token, {
            "jsonrpc": "2.0", "id": f"i{next(self._ids)}", "method": "initialize",
            "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                       "clientInfo": {"name": "selfmcp-hub", "version": "0"}}},
            self.call_timeout_s)
        if not isinstance(res, Mapping) or "result" not in res:
            raise RunnerError("connector did not initialize")
        await self.bridge.rpc(live.socket, live.token,
                              {"jsonrpc": "2.0", "method": "notifications/initialized"},
                              self.call_timeout_s)
        live.initialized = True

    async def rpc(self, instance_id: str, method: str, params: Mapping[str, Any],
                  *, timeout_s: float | None = None) -> Any:
        """One JSON-RPC request to the connector; returns ``result``. A vanished runner
        (idle stop, crash) is started again once.

        Only idempotent methods are retried after any failure. Others (``tools/call``) are
        retried only when the request clearly never reached the connector: the socket was
        missing or refused, the bridge refused the token (a new child process) or answered
        "connector is not running" before writing to it. A reply lost after the connector
        may have acted fails the call instead of running it twice (ADR 0033)."""
        from selfmcp_orchestrator.bridge_client import BridgeError

        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method,
               "params": dict(params)}
        idempotent = method in IDEMPOTENT_METHODS
        for attempt in (1, 2):
            live = await self._ensure(instance_id)
            try:
                res = await self.bridge.rpc(live.socket, live.token, msg,
                                            timeout_s or self.call_timeout_s)
                break
            except (BridgeError, OSError) as exc:
                status = getattr(exc, "status", 0)
                self._live.pop(instance_id, None)
                retry = (idempotent and status not in (400, 413, 504)) or _not_sent(exc)
                if attempt == 2 or not retry:
                    raise RunnerError(f"bridge: {default_scrubber.scrub(str(exc))[:300]}"
                                      ) from None
            except Exception as exc:  # httpx transport errors: socket gone
                self._live.pop(instance_id, None)
                if attempt == 2 or not (idempotent or _not_sent(exc)):
                    raise RunnerUnavailable(f"connector unreachable: {type(exc).__name__}"
                                            ) from None
        if not isinstance(res, Mapping):
            raise RunnerError("connector answered with a non-object")
        if "error" in res:
            err = res["error"] if isinstance(res["error"], Mapping) else {}
            raise RunnerError(str(err.get("message", "connector error"))[:300])
        return res.get("result")

    async def list_tools(self, instance_id: str) -> list[ToolDef]:
        out: list[ToolDef] = []
        cursor: str | None = None
        for _ in range(20):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            result = await self.rpc(instance_id, "tools/list", params)
            tools = result.get("tools") if isinstance(result, Mapping) else None
            if not isinstance(tools, list):
                raise RunnerError("tools/list answered without a tool list")
            for t in tools:
                td = _tool_def(t)
                if td is not None:
                    out.append(td)
            nxt = result.get("nextCursor") if isinstance(result, Mapping) else None
            if not isinstance(nxt, str) or not nxt or len(out) >= MAX_TOOLS:
                break
            cursor = nxt
        return out[:MAX_TOOLS]

    async def call_tool(self, instance_id: str, name: str, args: Mapping[str, Any]
                        ) -> ToolResult:
        result = await self.rpc(instance_id, "tools/call",
                                {"name": name, "arguments": dict(args)})
        return to_result(result)

    # ---- events (BridgeEvents port) and secret updates
    async def poll(self, instance_id: str, after: str | None
                   ) -> tuple[Sequence[Any], str | None]:
        """Events since ``after`` of a running service instance. The cursor carries a
        fingerprint of the bridge token: a restarted bridge counts from 0 again."""
        st = await self._status(instance_id)
        if st is None or st.state != "running" or not st.socket or not st.app_token:
            await asyncio.sleep(1)
            return [], after
        fp = hashlib.sha256(str(st.app_token).encode()).hexdigest()[:12]
        seq = 0
        if after and after.startswith(fp + ":"):
            with contextlib.suppress(ValueError):
                seq = int(after.split(":", 1)[1])
        data = await self.bridge.events(str(st.socket), str(st.app_token), after=seq,
                                        wait_s=20)
        items = []
        for ev in data.get("events") or []:
            if isinstance(ev, Mapping):
                items.append({k: v for k, v in ev.items() if k != "seq"})
        nxt = data.get("next")
        cursor = f"{fp}:{int(nxt)}" if isinstance(nxt, int) else after
        await self._drain(instance_id, st)
        return items, cursor

    async def drain_secret_updates(self, instance_id: str) -> None:
        st = await self._status(instance_id)
        if st is not None and st.state == "running" and st.socket and st.app_token:
            await self._drain(instance_id, st)

    async def _drain(self, instance_id: str, st: Any) -> None:
        if self.on_secret_update is None:
            return
        fp = hashlib.sha256(str(st.app_token).encode()).hexdigest()[:12]
        cur_fp, seq = self._secret_cursor.get(instance_id, (fp, 0))
        if cur_fp != fp:
            seq = 0
        try:
            data = await self.bridge.secret_updates(str(st.socket), str(st.app_token),
                                                    after=seq, wait_s=0)
        except Exception:
            return
        for upd in (data.get("updates") or [])[:32]:
            if isinstance(upd, Mapping):
                with contextlib.suppress(ConnectorError):
                    await self.on_secret_update(instance_id,
                                                {k: v for k, v in upd.items() if k != "seq"})
        nxt = data.get("next")
        self._secret_cursor[instance_id] = (fp, int(nxt) if isinstance(nxt, int) else seq)


def _tool_def(t: Any) -> ToolDef | None:
    if not isinstance(t, Mapping) or not isinstance(t.get("name"), str):
        return None
    name = t["name"][:128]
    schema = t.get("inputSchema")
    ann = t.get("annotations")
    return ToolDef(name=name, description=str(t.get("description") or "")[:4000],
                   input_schema=dict(schema) if isinstance(schema, Mapping)
                   else {"type": "object"},
                   annotations=dict(ann) if isinstance(ann, Mapping) else None)


def to_result(result: Any) -> ToolResult:
    if not isinstance(result, Mapping):
        return ToolResult.text("connector answered without a result", is_error=True)
    content = result.get("content")
    blocks = [dict(b) for b in content if isinstance(b, Mapping)] \
        if isinstance(content, list) else []
    sc = result.get("structuredContent")
    return ToolResult(content=blocks, structured=dict(sc) if isinstance(sc, Mapping) else None,
                      is_error=bool(result.get("isError")))


class RunnerTools:
    """Transport provider of one runner instance (wrapped by ``ConnectorInstanceProvider``).
    The tool list is cached per bridge-independent key (pin + manifest hash): listing an
    on-demand connector starts its runner, so it happens once per approved artifact."""

    kind: Literal["runner"] = "runner"

    def __init__(self, orch: RunnerOrchestrator, instance_id: str, namespace: str,
                 key: Callable[[], Awaitable[str]]) -> None:
        self.orch = orch
        self.id = instance_id
        self.namespace = namespace
        self._key = key
        self._cache: tuple[str, list[ToolDef]] | None = None
        self._callbacks: list[ToolsChangedCallback] = []

    async def list_tools(self) -> list[ToolDef]:
        key = await self._key()
        if self._cache is not None and self._cache[0] == key:
            return list(self._cache[1])
        tools = await self.orch.list_tools(self.id)
        self._cache = (key, tools)
        return list(tools)

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        return await self.orch.call_tool(self.id, name, args)

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self._callbacks.append(cb)

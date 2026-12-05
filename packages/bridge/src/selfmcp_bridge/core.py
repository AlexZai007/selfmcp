"""The bridge: one connector child on stdio, the app on a Unix socket, the connector on loopback.

App side (Unix socket, bearer ``SELFMCP_BRIDGE_APP_TOKEN``):
  POST /mcp            JSON-RPC message -> child; requests answered as application/json
  GET  /mcp            SSE stream of child-initiated messages (notifications, requests);
                       one reader at a time: a new GET ends the older stream and gets the
                       child's requests the app has not answered yet once more
  DELETE /mcp          end the session (no-op)
  GET  /events         ?after=<seq>&wait=<s>&limit=<n> long-poll of emitted events
  GET  /secret_updates ?after=<seq>&wait=<s> long-poll of secret_update messages
  GET  /healthz        child state and the bridge's own RSS
Connector side (TCP loopback, bearer ``SELFMCP_BRIDGE_TOKEN``):
  POST /emit           {"type", "data"}   declared types only, <= 16 KB, 20/s burst 100
  POST /secret_update  {"slot", "value"}  declared output slots only

Untrusted by design (ADR 0020 #10): the app re-checks everything it receives from here.
Threads, not asyncio: the bridge must stay under 15 MB RSS (ADR 0020 #34, ADR 0029).
"""

from __future__ import annotations

import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

from selfmcp_bridge.httpmini import (
    READ_TIMEOUT_S,
    HttpError,
    Request,
    bearer_ok,
    encode_response,
    read_request,
    sse_event,
    sse_head,
)
from selfmcp_bridge.queues import CursorQueue, MessageQueue, TokenBucket

if TYPE_CHECKING:  # typing, dataclasses, contextlib, hmac stay unimported (ADR 0020 #34)
    from collections.abc import Callable
    from typing import Any, BinaryIO

    Handler = Callable[[Request, BinaryIO], bytes | None]

EVENT_MAX_BYTES = 16 * 1024
EVENT_QUEUE_MAX = 10_000
EVENT_QUEUE_BYTES = 2 * 1024 * 1024      # keeps RSS bounded when the app stops polling
SECRET_QUEUE_MAX = 100
SECRET_QUEUE_BYTES = 1024 * 1024
SECRET_VALUE_MAX = 64 * 1024
LOOPBACK_BODY_MAX = 64 * 1024
APP_BODY_MAX = 4 * 1024 * 1024
CHILD_LINE_MAX = 32 * 1024 * 1024
SERVER_MSG_QUEUE_MAX = 1_000
UNANSWERED_MAX = 256  # delivered child requests kept for redelivery to a newer stream
MAX_CONNECTIONS = 64
RESERVED_PREFIX = "__"
PRIVATE_ENV = ("SELFMCP_BRIDGE_APP_TOKEN",)
FILE_ENV_PREFIX = "SELFMCP_BRIDGE_FILE_"  # config files (ADR 0100), never passed on
FILES_DIR = "/config"

class Config:
    def __init__(self, *, socket_path: str = "/run/bridge/bridge.sock", app_token: str = "",
                 loopback_host: str = "127.0.0.1", loopback_port: int = 8081,
                 connector_token: str = "", event_types: frozenset[str] = frozenset(),
                 output_slots: frozenset[str] = frozenset(), child_uid: int | None = 10001,
                 bridge_uid: int | None = 10002, call_timeout_s: float = 900.0,
                 rate_per_s: float = 20.0, burst: int = 100,
                 argv: list[str] | None = None,
                 files: list[tuple[str, str]] | None = None) -> None:
        self.socket_path, self.app_token = socket_path, app_token
        self.loopback_host, self.loopback_port = loopback_host, loopback_port
        self.connector_token = connector_token
        self.event_types, self.output_slots = event_types, output_slots
        self.child_uid, self.bridge_uid = child_uid, bridge_uid
        self.call_timeout_s, self.rate_per_s, self.burst = call_timeout_s, rate_per_s, burst
        self.argv = list(argv or [])
        self.files = list(files or [])  # (path under /config, base64 content)

    @classmethod
    def from_env(cls, argv: list[str], env: dict[str, str] | None = None) -> Config:
        env = dict(os.environ if env is None else env)

        def csv(name: str) -> frozenset[str]:
            return frozenset(x.strip() for x in env.get(name, "").split(",") if x.strip())

        def uid(name: str, default: int) -> int | None:
            v = env.get(name, str(default))
            return None if v in ("", "none") else int(v)

        port = env.get("SELFMCP_BRIDGE_LISTEN", "127.0.0.1:8081").rsplit(":", 1)
        return cls(
            socket_path=env.get("SELFMCP_BRIDGE_SOCKET", "/run/bridge/bridge.sock"),
            app_token=env.get("SELFMCP_BRIDGE_APP_TOKEN", ""),
            loopback_host=port[0], loopback_port=int(port[1]),
            connector_token=env.get("SELFMCP_BRIDGE_TOKEN", ""),
            event_types=csv("SELFMCP_BRIDGE_EVENT_TYPES"),
            output_slots=csv("SELFMCP_BRIDGE_OUTPUT_SLOTS"),
            child_uid=uid("SELFMCP_BRIDGE_CHILD_UID", 10001),
            bridge_uid=uid("SELFMCP_BRIDGE_UID", 10002),
            call_timeout_s=float(env.get("SELFMCP_BRIDGE_CALL_TIMEOUT_S", "900")),
            argv=argv,
            files=[(str(d.get("p", "")), str(d.get("b", ""))) for d in (
                json.loads(v) for k, v in sorted(env.items())
                if k.startswith(FILE_ENV_PREFIX))],
        )


def write_files(files: list[tuple[str, str]], root: str = FILES_DIR) -> None:
    """Write the config files (ADR 0100) under ``root`` while still root. The runner has no
    CAP_CHOWN: the tmpfs is mounted ``gid=<connector>,mode=2750`` so every file and folder
    made here is root-owned in the connector's group (setgid); files 0440, folders 2750.
    The MCP can read them, never change them. Paths were validated by the orchestrator;
    checked again here."""
    import binascii

    base = os.path.realpath(root)
    for path, b64 in files:
        rel = path[len(FILES_DIR) + 1:] if path.startswith(FILES_DIR + "/") else ""
        target = os.path.realpath(os.path.join(base, rel))
        if not rel or ".." in rel.split("/") or not target.startswith(base + os.sep):
            raise SystemExit(f"selfmcp-bridge: bad file path {path!r}")
        os.makedirs(os.path.dirname(target), mode=0o2750, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o440)
        try:
            os.write(fd, binascii.a2b_base64(b64))
        finally:
            os.close(fd)
        os.chmod(target, 0o440)


def rss_kb() -> int:
    """Current RSS in KiB (Linux /proc), else peak RSS from getrusage."""
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak // 1024 if sys.platform == "darwin" else peak


class _Pending:
    __slots__ = ("done", "orig_id", "result")

    def __init__(self, orig_id: Any) -> None:
        self.orig_id = orig_id
        self.done = threading.Event()
        self.result: dict[str, Any] | None = None


class _Server(socketserver.ThreadingMixIn):
    daemon_threads = True
    block_on_close = False
    max_body = LOOPBACK_BODY_MAX
    handler: Handler
    slots: threading.BoundedSemaphore


class _UnixServer(_Server, socketserver.UnixStreamServer):
    pass


class _TcpServer(_Server, socketserver.TCPServer):
    allow_reuse_address = True


class _Conn(socketserver.StreamRequestHandler):
    server: _Server  # type: ignore[assignment]

    def setup(self) -> None:
        self.request.settimeout(READ_TIMEOUT_S)
        super().setup()

    def handle(self) -> None:
        srv = self.server
        if not srv.slots.acquire(blocking=False):
            try:  # noqa: SIM105 - no contextlib import (RSS budget)
                self.wfile.write(encode_response(503, {"error": "too many connections"}))
            except OSError:
                pass
            return
        try:
            try:
                req = read_request(self.rfile, srv.max_body)  # type: ignore[arg-type]
                out = srv.handler(req, self.wfile)  # type: ignore[arg-type]
            except HttpError as e:
                out = encode_response(e.status, {"error": e.message})
            except (OSError, ValueError):
                return
            except Exception:  # never let one connection take the bridge down
                out = encode_response(500, {"error": "internal"})
            if out is not None:
                try:  # noqa: SIM105 - no contextlib import (RSS budget)
                    self.wfile.write(out)
                except OSError:
                    pass
        finally:
            srv.slots.release()


class Bridge:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.proc: subprocess.Popen[bytes] | None = None
        self.pending: dict[str, _Pending] = {}
        self.pending_lock = threading.Lock()
        self.next_id = 0
        self.server_msgs = MessageQueue(SERVER_MSG_QUEUE_MAX)  # (message, pending ids)
        self.stream_gen = 0  # the newest GET /mcp; older streams stop when it moves on
        self.stream_lock = threading.Lock()
        self.unanswered: dict[str, Any] = {}  # delivered child requests, by JSON id
        self.events = CursorQueue(EVENT_QUEUE_MAX, EVENT_QUEUE_BYTES)
        self.secret_updates = CursorQueue(SECRET_QUEUE_MAX, SECRET_QUEUE_BYTES)
        self.bucket = TokenBucket(cfg.rate_per_s, cfg.burst)
        self.rejected: dict[str, int] = {}
        self.session_id = os.urandom(12).hex()
        self.write_lock = threading.Lock()
        self.exit_code: int | None = None
        self.ready = threading.Event()
        self._done = threading.Event()
        self._servers: list[socketserver.BaseServer] = []

    # ------------------------------------------------------------------ child
    def child_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if k not in PRIVATE_ENV and not k.startswith(FILE_ENV_PREFIX)}
        env["SELFMCP_BRIDGE_URL"] = f"http://{self.cfg.loopback_host}:{self.cfg.loopback_port}"
        return env

    def spawn(self) -> None:
        if not self.cfg.argv:
            raise SystemExit("selfmcp-bridge: no connector command given after --")
        kw: dict[str, Any] = {}
        if os.geteuid() == 0 and self.cfg.child_uid is not None:
            kw.update(user=self.cfg.child_uid, group=self.cfg.child_uid, extra_groups=[])
        self.proc = subprocess.Popen(  # noqa: S603 - the manifest's entrypoint, by design
            self.cfg.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
            env=self.child_env(), **kw)

    def drop_privileges(self) -> None:
        if os.geteuid() != 0 or self.cfg.bridge_uid is None:
            return
        os.setgroups([])
        os.setgid(self.cfg.bridge_uid)
        os.setuid(self.cfg.bridge_uid)

    def pump_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        out = self.proc.stdout
        while True:
            line = out.readline(CHILD_LINE_MAX + 1)
            if not line:
                break
            if len(line) > CHILD_LINE_MAX:
                self.reject("child_line_too_long")
                break
            try:
                msg = json.loads(line)
            except ValueError:
                self.reject("child_not_json")
                continue
            if not isinstance(msg, dict):
                self.reject("child_not_object")
                continue
            self.route_from_child(msg)
        self.fail_pending("connector exited")

    def route_from_child(self, msg: dict[str, Any]) -> None:
        is_response = "method" not in msg and ("result" in msg or "error" in msg)
        if is_response:
            p = None
            if isinstance(msg.get("id"), str):
                with self.pending_lock:
                    p = self.pending.pop(msg["id"], None)
            if p is None:
                self.reject("child_unmatched_response")
                return
            p.result = {**msg, "id": p.orig_id}
            p.done.set()
            return
        # Which of the app's requests were waiting when the child sent this: stdio does
        # not say which call a question belongs to, and by the time the app reads it that
        # call may be over and another one running.
        with self.pending_lock:
            waiting = [p.orig_id for p in self.pending.values()]
        before = self.server_msgs.dropped
        self.server_msgs.put((msg, waiting))
        if self.server_msgs.dropped != before:
            self.reject("server_msg_dropped")

    def fail_pending(self, why: str) -> None:
        with self.pending_lock:
            items = list(self.pending.values())
            self.pending.clear()
        for p in items:
            p.result = {"jsonrpc": "2.0", "id": p.orig_id,
                        "error": {"code": -32000, "message": why}}
            p.done.set()

    def to_child(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin or self.proc.poll() is not None:
            raise HttpError(503, "connector is not running")
        data = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        with self.write_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (BrokenPipeError, ConnectionResetError, ValueError):
                raise HttpError(503, "connector is not running") from None

    def reject(self, reason: str) -> None:
        self.rejected[reason] = self.rejected.get(reason, 0) + 1

    # ------------------------------------------------------------------ app side
    def handle_app(self, req: Request, w: BinaryIO) -> bytes | None:
        if not bearer_ok(req, self.cfg.app_token):
            raise HttpError(401)
        if req.path == "/mcp":
            if req.method == "POST":
                return self.mcp_post(req)
            if req.method == "GET":
                self.mcp_stream(w)
                return None
            if req.method == "DELETE":
                return encode_response(200, {})
            raise HttpError(405)
        if req.method != "GET":
            raise HttpError(405)
        if req.path == "/events":
            return self.poll(self.events, req, "events")
        if req.path == "/secret_updates":
            return self.poll(self.secret_updates, req, "updates")
        if req.path == "/healthz":
            return encode_response(200, self.health())
        raise HttpError(404)

    def health(self) -> dict[str, Any]:
        code = self.proc.poll() if self.proc else None
        return {"child": "running" if self.proc and code is None else "exited",
                "child_exit": code, "rss_kb": rss_kb(), "rejected": dict(self.rejected),
                "events_seq": self.events.seq, "events_dropped": self.events.dropped}

    def mcp_post(self, req: Request) -> bytes:
        msg = req.json()
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise HttpError(400, "expected one JSON-RPC 2.0 message")
        headers = {"Mcp-Session-Id": self.session_id}
        if "method" in msg and "id" in msg:
            with self.pending_lock:
                self.next_id += 1
                internal = f"b{self.next_id}"
                p = _Pending(msg["id"])
                self.pending[internal] = p
            self.to_child({**msg, "id": internal})
            if not p.done.wait(self.cfg.call_timeout_s):
                with self.pending_lock:
                    self.pending.pop(internal, None)
                raise HttpError(504, "connector did not answer in time")
            return encode_response(200, p.result, headers=headers)
        if "method" not in msg and "id" in msg:  # the answer to a request of the child
            with self.stream_lock:
                self.unanswered.pop(json.dumps(msg["id"]), None)
        self.to_child(msg)  # notification, or a response to a child-initiated request
        return encode_response(202, b"", headers=headers)

    def mcp_stream(self, w: BinaryIO) -> None:
        """One reader at a time. An older stream may sit on a dead socket for a long while
        (a write to a closed peer can still succeed), so it must never take a message the
        newer one is waiting for: a new GET ends it, and what was only *delivered*, not
        answered, goes out again. Nothing is taken from the queue for good until written
        by the current stream."""
        with self.stream_lock:
            self.stream_gen += 1
            mine = self.stream_gen
            self.server_msgs.unget(list(self.unanswered.values()))  # also wakes the older
            self.unanswered.clear()

        def alive() -> bool:
            return mine == self.stream_gen and not self._done.is_set()

        w.write(sse_head({"Mcp-Session-Id": self.session_id}))
        w.flush()
        while alive():
            item = self.server_msgs.get(15, alive)
            if item is None:
                if alive():
                    w.write(b": keepalive\n\n")
                    w.flush()
                continue
            try:
                w.write(sse_event(item[0], item[1]))
                w.flush()
            except OSError:
                self.server_msgs.unget([item])
                raise
            with self.stream_lock:
                if mine != self.stream_gen:  # replaced while writing: the peer is gone
                    self.server_msgs.unget([item])
                    return
                mid = item[0].get("id")
                if "method" in item[0] and isinstance(mid, str | int):
                    if len(self.unanswered) >= UNANSWERED_MAX:
                        del self.unanswered[next(iter(self.unanswered))]
                        self.reject("unanswered_dropped")
                    self.unanswered[json.dumps(mid)] = item

    def poll(self, q: CursorQueue, req: Request, key: str) -> bytes:
        try:
            after = int(req.query.get("after", "0"))
            wait = min(max(float(req.query.get("wait", "0")), 0.0), 25.0)
            limit = min(max(int(req.query.get("limit", "500")), 1), 1000)
        except ValueError:
            raise HttpError(400, "bad query") from None
        items = q.wait_after(after, limit, wait)
        nxt = items[-1].seq if items else max(after, 0)
        return encode_response(200, {key: [{"seq": i.seq, **i.payload} for i in items],
                                     "next": nxt, "dropped": q.dropped})

    # ------------------------------------------------------------------ connector side
    def handle_loopback(self, req: Request, w: BinaryIO) -> bytes | None:
        if not bearer_ok(req, self.cfg.connector_token):
            raise HttpError(401)
        if req.method != "POST":
            raise HttpError(405)
        body = req.json()
        if not isinstance(body, dict):
            raise HttpError(400, "expected an object")
        if req.path == "/emit":
            return self.emit(body)
        if req.path == "/secret_update":
            return self.secret_update(body)
        raise HttpError(404)

    def emit(self, body: dict[str, Any]) -> bytes:
        etype, data = body.get("type"), body.get("data")
        if not isinstance(etype, str) or not etype or etype.startswith(RESERVED_PREFIX):
            self.reject("event_type_invalid")
            raise HttpError(400, "event type is empty or reserved")
        if etype not in self.cfg.event_types:
            self.reject("event_type_undeclared")
            raise HttpError(403, "event type is not declared in the manifest")
        if not isinstance(data, dict):
            raise HttpError(400, "data must be an object")
        size = len(json.dumps(data, separators=(",", ":")).encode())
        if size > EVENT_MAX_BYTES:
            self.reject("event_too_large")
            raise HttpError(413, "event data larger than 16 KB")
        if not self.bucket.take():
            self.reject("event_rate")
            raise HttpError(429, "event rate over 20/s")
        seq = self.events.put({"type": etype, "data": data, "ts": time.time()},
                              size + len(etype) + 64)
        return encode_response(202, {"seq": seq})

    def secret_update(self, body: dict[str, Any]) -> bytes:
        slot, value = body.get("slot"), body.get("value")
        if not isinstance(slot, str) or slot not in self.cfg.output_slots:
            self.reject("secret_slot_undeclared")
            raise HttpError(403, "slot is not a declared output slot")
        if not isinstance(value, str) or not value or len(value) > SECRET_VALUE_MAX:
            raise HttpError(400, "value must be a non-empty string up to 64 KB")
        self.secret_updates.put({"slot": slot, "value": value}, len(value) + len(slot) + 32)
        return encode_response(202, {})

    # ------------------------------------------------------------------ servers
    def _serve(self, srv: socketserver.BaseServer, handler: Handler, max_body: int) -> None:
        srv.handler = handler  # type: ignore[attr-defined]
        srv.max_body = max_body  # type: ignore[attr-defined]
        srv.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)  # type: ignore[attr-defined]
        self._servers.append(srv)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5},
                         daemon=True).start()

    def run(self) -> int:
        cfg = self.cfg
        loopback = _TcpServer((cfg.loopback_host, cfg.loopback_port), _Conn)
        self._serve(loopback, self.handle_loopback, LOOPBACK_BODY_MAX)
        if cfg.files:
            write_files(cfg.files)
        self.spawn()
        self.drop_privileges()
        try:  # noqa: SIM105 - no contextlib import (RSS budget)
            os.unlink(cfg.socket_path)
        except FileNotFoundError:
            pass
        app = _UnixServer(cfg.socket_path, _Conn)
        # The app runs under another uid; the bearer, not the file mode, is the check.
        os.chmod(cfg.socket_path, 0o666)  # noqa: S103
        self._serve(app, self.handle_app, APP_BODY_MAX)
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: self.close_stdin())
        pump = threading.Thread(target=self.pump_stdout, daemon=True)
        pump.start()
        self.ready.set()
        assert self.proc
        code = self.proc.wait()
        pump.join(5)
        self._done.set()
        for srv in self._servers:
            srv.shutdown()
            srv.server_close()
        try:  # noqa: SIM105 - no contextlib import (RSS budget)
            os.unlink(cfg.socket_path)
        except OSError:
            pass
        self.exit_code = code if code >= 0 else 128 - code
        return self.exit_code

    def close_stdin(self) -> None:
        """SIGTERM: MCP stdio servers exit on EOF; the bridge cannot signal the child's uid."""
        if self.proc and self.proc.stdin and not self.proc.stdin.closed:
            try:  # noqa: SIM105 - no contextlib import (RSS budget)
                self.proc.stdin.close()
            except OSError:
                pass
            timer = threading.Timer(10, lambda: os._exit(143))  # init reaps the rest
            timer.daemon = True
            timer.start()


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--":
        args = args[1:]
    cfg = Config.from_env(args)
    socket.setdefaulttimeout(None)
    sys.exit(Bridge(cfg).run())

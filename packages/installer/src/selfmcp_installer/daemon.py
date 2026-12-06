"""The install daemon (ARCH §13.1, §13.3; PLAN M5 WS-Flow).

``selfmcp-install start`` writes the first state, spawns this module as a detached
process and returns at once. The daemon owns the run: it starts the local wizard, applies
the 13 phases one ``step`` at a time, saves the state after every step (local copy
owner-only, server copy through ``ServerStateStore`` when one exists) and waits for the
owner on ``NEEDS_USER`` / ``FAILED`` until the wizard's Retry or ``selfmcp-install resume``.

Everything the OS decides goes through ``Host`` (paths, owner-only ACLs, detaching, the
browser, the clipboard, commands), so the Windows behaviour runs in tests on any host.

Files in ``~/.selfmcp`` (owner-only, ``chmod 700`` / ``icacls``):
``install-state.json`` (no secrets, ADR 0061 #3), ``install.log`` (plain lines, secret
words masked), ``daemon.json`` (pid + process start time; no secret), ``control/``
(``retry`` / ``reopen`` request files the CLI drops for a running daemon).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import SecretStr, ValidationError

from selfmcp_core.connectors.secretscan import secret_value_reason
from selfmcp_installer.contracts.phase import (
    PROBLEMS_KEY,
    NeedsUser,
    Phase,
    status_line,
    step,
)
from selfmcp_installer.contracts.state import (
    FINISHED,
    InstallState,
    StateError,
    dump_state,
    load_state,
    merge_server_copy,
)
from selfmcp_installer.contracts.types import PHASE_ORDER, OsName, PhaseId
from selfmcp_installer.contracts.ui import Answers, Form, WizardBridge
from selfmcp_installer.progress import RUN_LATER, Problem, ProblemLog
from selfmcp_installer.upload.api import InstallerApi, OwnerSessionSource

HostKind = Literal["macos", "windows", "linux"]
STATE_FILE = "install-state.json"
LOG_FILE = "install.log"
LAUNCH_FILE = "launch.json"  # daemon options of `start`, reused by `resume`
PID_FILE = "daemon.json"
CONTROL_DIR = "control"
RETRY, REOPEN = "retry", "reopen"
# Windows CreateProcess flags (winbase.h); constants so the kwargs are testable anywhere.
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
STOPPED_HINT = "the installer process stopped; run: selfmcp-install resume"
REPLACE_TRIES = 8  # ~5 s in all with the backoff
# Phases every later one needs (no server or owner account without them): an error there
# pauses with Retry only. Any other phase is skipped on an unexpected error, or on the
# owner's "Skip this step", and the install goes on (owner rule, 2026-12-06).
ESSENTIAL: frozenset[PhaseId] = frozenset({"preflight", "wizard", "ssh", "provision",
                                           "owner"})


def _short(text: str) -> str:
    one = " ".join(str(text).split())
    return one[:400] if one else "no details"


def _safe_phase(state: InstallState, pid: PhaseId, **changes: Any) -> InstallState:
    """``with_phase`` whose message can never be what crashes the daemon."""
    try:
        return state.with_phase(pid, **changes)
    except ValidationError:
        return state.with_phase(pid, **{**changes, "message": "unexpected error (details "
                                        "in ~/.selfmcp/install.log)"})


# ---------------------------------------------------------------------- host


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""

    def text(self) -> str:
        return decode_output(self.stdout)


def decode_output(raw: bytes) -> str:
    """Command output as text. ``wsl.exe`` writes UTF-16LE; everything else UTF-8."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or (len(raw) > 1 and b"\x00" in raw[:64]):
        return raw.decode("utf-16-le", errors="replace").lstrip("﻿").replace("\x00", "")
    return raw.decode("utf-8", errors="replace")


class CommandRunner(Protocol):
    def __call__(self, argv: Sequence[str], *, input: bytes | None = None,
                 timeout: float = 60.0) -> Completed: ...


def run_command(argv: Sequence[str], *, input: bytes | None = None,
                timeout: float = 60.0) -> Completed:
    """The real runner: no shell, captured output, never raises on a non-zero exit."""
    try:
        p = subprocess.run(list(argv), input=input, capture_output=True,  # noqa: S603
                           timeout=timeout, check=False)
    except FileNotFoundError:
        return Completed(127, b"", b"not found")
    except subprocess.TimeoutExpired:
        return Completed(124, b"", b"timed out")
    return Completed(p.returncode, p.stdout, p.stderr)


def current_kind() -> HostKind:
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt":
        return "windows"
    return "linux"


@dataclass(frozen=True)
class Host:
    """The computer the installer runs on. ``kind`` and ``env`` are data, so a test on
    macOS can be a Windows host (``Host(kind="windows", env={...}, runner=fake)``)."""

    kind: HostKind
    env: Mapping[str, str]
    runner: CommandRunner = run_command
    which: Callable[[str], str | None] = shutil.which
    python: str = sys.executable
    replace: Callable[[Path, Path], None] = os.replace
    sleep: Callable[[float], None] = time.sleep

    @classmethod
    def current(cls) -> Host:
        return cls(kind=current_kind(), env=dict(os.environ))

    @property
    def os_name(self) -> OsName:
        """The installer's OS for the state: Linux runs only in CI with a fixture and
        reports as macOS (same POSIX path rules)."""
        return "windows" if self.kind == "windows" else "macos"

    def home(self) -> Path:
        key = "USERPROFILE" if self.kind == "windows" else "HOME"
        value = self.env.get(key)
        if not value:
            raise NeedsUser(f"the {key} environment variable is not set; open a normal "
                            "terminal (not a sandbox) and run the command again")
        return Path(value)

    def user(self) -> str:
        key = "USERNAME" if self.kind == "windows" else "USER"
        return self.env.get(key) or "owner"

    # -- owner-only files ---------------------------------------------------

    def owner_only_dir(self, path: Path) -> None:
        """Create ``path`` (and parents) so only the owner can read it."""
        path.mkdir(parents=True, exist_ok=True)
        if self.kind == "windows":
            self._icacls(path, "(OI)(CI)F")
        else:
            path.chmod(0o700)

    def write_private(self, path: Path, data: bytes) -> None:
        """Atomically replace ``path`` with ``data``; the new file is owner-only before a
        byte is written (temp file + ``os.replace``; nothing is deleted)."""
        tmp = path.with_name(f".{path.name}.tmp")
        if tmp.exists():
            os.replace(tmp, path.with_name(f".{path.name}.stale"))
        if self.kind == "windows":
            tmp.touch(exist_ok=False)
            self._icacls(tmp, "F")
            with tmp.open("r+b") as fh:
                fh.write(data)
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        self._replace(tmp, path)

    def _replace(self, tmp: Path, path: Path) -> None:
        """Windows: a reader (``status --wait`` polls every second) holding ``path`` open
        makes ``MoveFileEx`` fail with ``PermissionError`` for a moment; retry briefly."""
        tries = REPLACE_TRIES if self.kind == "windows" else 1
        for i in range(tries):
            try:
                self.replace(tmp, path)
                return
            except PermissionError:
                if i == tries - 1:
                    raise
                self.sleep(0.02 * 2**i)

    def _icacls(self, path: Path, rights: str) -> None:
        got = self.runner(["icacls", str(path), "/inheritance:r", "/grant:r",
                           f"{self.user()}:{rights}"])
        if got.returncode != 0:
            raise NeedsUser(f"could not make {path} private to your account (icacls "
                            "failed); check that you own this folder and run resume")

    # -- processes ------------------------------------------------------------

    def daemon_argv(self, home: Path, *extra: str) -> list[str]:
        exe = self.python
        if self.kind == "windows":  # no console window for the detached daemon
            pyw = Path(exe).with_name("pythonw.exe")
            if pyw.name != Path(exe).name and pyw.exists():
                exe = str(pyw)
        return [exe, "-m", "selfmcp_installer.daemon", "--home", str(home), *extra]

    def detach_kwargs(self) -> dict[str, Any]:
        if self.kind == "windows":
            return {"creationflags": DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                    "close_fds": True}
        return {"start_new_session": True, "close_fds": True}

    def open_url(self, url: str) -> bool:
        argv = {"macos": ["open", url],
                "windows": ["rundll32", "url.dll,FileProtocolHandler", url],
                "linux": ["xdg-open", url]}[self.kind]
        return self.runner(argv, timeout=15).returncode == 0

    def copy_to_clipboard(self, text: str) -> bool:
        argv = {"macos": ["pbcopy"],
                "windows": ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                            "$input | Set-Clipboard"],
                "linux": ["xclip", "-selection", "clipboard"]}[self.kind]
        return self.runner(argv, input=text.encode("utf-8"), timeout=15).returncode == 0

    def disk_free(self, path: Path) -> int:
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return shutil.disk_usage(probe).free


def process_start_time(pid: int) -> float | None:
    import psutil

    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError):
        return None


def pid_alive(pid: int, started: float | None) -> bool:
    """The process exists and is the one we recorded (pid reuse is not "alive")."""
    now = process_start_time(pid)
    if now is None:
        return False
    return started is None or abs(now - started) < 1.0


# ---------------------------------------------------------------------- home


@dataclass(frozen=True)
class SelfmcpHome:
    """``~/.selfmcp``: the only place the installer writes on this computer."""

    root: Path
    host: Host

    @classmethod
    def of(cls, host: Host, root: Path | None = None) -> SelfmcpHome:
        return cls(root=root or host.home() / ".selfmcp", host=host)

    @property
    def state_path(self) -> Path:
        return self.root / STATE_FILE

    @property
    def log_path(self) -> Path:
        return self.root / LOG_FILE

    @property
    def pid_path(self) -> Path:
        return self.root / PID_FILE

    @property
    def control(self) -> Path:
        return self.root / CONTROL_DIR

    def ensure(self) -> list[str]:
        """Create the folder owner-only; return warnings (sync root). A folder that cannot
        be written is the sandbox signal of ARCH §13.1 → ``NeedsUser``."""
        try:
            self.host.owner_only_dir(self.root)
            self.host.owner_only_dir(self.control)
            probe = self.root / ".write-probe"
            probe.write_bytes(b"ok")
            os.replace(probe, self.root / ".write-ok")
        except OSError:
            raise NeedsUser(
                f"the installer cannot write {self.root}. It is probably running in a "
                "sandbox: allow file access for this command (Codex: approve it with "
                "network and file access) and run it again") from None
        return self.sync_warnings()

    def sync_warnings(self) -> list[str]:
        from selfmcp_installer.paths import PathsError, sync_root_of

        try:
            kind = sync_root_of(self.root, self.host.os_name, self.host.env)
        except PathsError:
            return []
        if kind is None:
            return []
        return [f"{self.root} is inside a {kind} synced folder; its files (no passwords, "
                "but install details) are copied to your other devices"]

    # -- state ------------------------------------------------------------------

    def load(self) -> InstallState | None:
        if not self.state_path.exists():
            return None
        return load_state(self.state_path.read_bytes())

    def save(self, state: InstallState) -> None:
        self.host.write_private(self.state_path, dump_state(state))

    def archive_state(self) -> Path | None:
        """``start --new``: keep the old state under a dated name (never deleted)."""
        if not self.state_path.exists():
            return None
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = self.root / f"install-state.{stamp}.json"
        os.replace(self.state_path, dest)
        return dest

    # -- launch options -------------------------------------------------------------

    @property
    def launch_path(self) -> Path:
        return self.root / LAUNCH_FILE

    def save_launch(self, args: Sequence[str]) -> None:
        """The daemon options of ``start`` (paths and image names only, never a secret),
        so ``resume`` after an interruption runs with the same images and key."""
        data = {"schema": "selfmcp.launch/v1", "args": [str(a) for a in args]}
        self.host.write_private(self.launch_path,
                                (json.dumps(data, indent=1) + "\n").encode("utf-8"))

    def launch_args(self) -> list[str]:
        try:
            data = json.loads(self.launch_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        args = data.get("args") if isinstance(data, dict) else None
        return [str(a) for a in args] if isinstance(args, list) else []

    # -- log ----------------------------------------------------------------------

    def log(self, line: str) -> None:
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        text = f"{stamp} {mask_secrets(line)}\n"
        new = not self.log_path.exists()
        if new:
            self.host.write_private(self.log_path, b"")
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(text)

    # -- daemon pid and control files --------------------------------------------

    def write_pid(self, pid: int) -> None:
        rec = {"pid": pid, "started": process_start_time(pid)}
        self.host.write_private(self.pid_path, json.dumps(rec).encode())

    def daemon_alive(self) -> bool:
        try:
            rec = json.loads(self.pid_path.read_text("utf-8"))
            return pid_alive(int(rec["pid"]), rec.get("started"))
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def request(self, what: str) -> None:
        self.control.mkdir(parents=True, exist_ok=True)
        (self.control / what).write_text(datetime.now(UTC).isoformat(), "utf-8")

    def take_request(self, what: str) -> bool:
        """Consume a control request (renamed aside, never deleted)."""
        f = self.control / what
        if not f.exists():
            return False
        with contextlib.suppress(OSError):
            os.replace(f, self.control / f".{what}.taken")
        return True


def mask_secrets(line: str) -> str:
    """Mask every word that carries a secret marker (entropy alone does not count)."""
    words = line.split(" ")
    return " ".join("«secret»" if len(w) >= 8 and (secret_value_reason(w) or "")
                    not in ("", "high-entropy string") else w for w in words)


# ---------------------------------------------------------------------- status


def read_status(home: SelfmcpHome) -> str:
    """What ``status`` prints: the contract ``status_line`` plus two cases it cannot
    see: no install yet, and a daemon that died while the install was unfinished."""
    try:
        state = home.load()
    except StateError as e:
        return f"FAILED: preflight: {e}"
    if state is None:
        return "FAILED: preflight: no install in progress; run: selfmcp-install start"
    line = status_line(state)
    if line == "DONE" or line.startswith("FAILED:"):
        return line
    if not home.daemon_alive():
        cur = state.current() or "recovery_kit"
        return f"FAILED: {cur}: {STOPPED_HINT}"
    return line


def is_final(line: str) -> bool:
    return line == "DONE" or line.startswith(("NEEDS_USER:", "FAILED:"))


async def wait_status(home: SelfmcpHome, seconds: float, *, poll: float = 1.0,
                      clock: Callable[[], float] | None = None) -> str:
    """``status --wait N``: return as soon as the line is final, else after N seconds."""
    loop = asyncio.get_running_loop()
    now = clock or loop.time
    deadline = now() + max(0.0, seconds)
    line = read_status(home)
    while not is_final(line) and now() < deadline:
        await asyncio.sleep(min(poll, max(0.0, deadline - now())))
        line = read_status(home)
    return line


# ---------------------------------------------------------------------- context


class ServerStateStore(Protocol):
    """The server copy at ``/opt/selfmcp/install-state.json`` (O14). Cloud: over SSH
    (WS-Provision); local mode has none (the local copy is the only one)."""

    async def pull(self) -> Mapping[str, Any] | None: ...
    async def push(self, data: Mapping[str, Any]) -> None: ...


class SetupTokenSource(Protocol):
    """Returns the one-time owner-setup token of the running server (cloud: over SSH,
    local: ``docker compose exec``). Kept in memory only."""

    async def __call__(self) -> SecretStr: ...


@dataclass
class KitMemory:
    """Secrets the recovery kit needs, in this process only (never in the state or log).
    A daemon restart loses them; the kit phase then gets them back from the server after
    the owner's password (new phrase, restic password, new TOTP recovery codes)."""

    recovery_phrase: SecretStr | None = None
    restic_password: SecretStr | None = None
    totp_recovery_codes: tuple[SecretStr, ...] = ()

    def clear(self) -> None:
        self.recovery_phrase = None
        self.restic_password = None
        self.totp_recovery_codes = ()


class DownloadSink(Protocol):
    def offer(self, filename: str, data: bytes, media_type: str) -> str:
        """Make ``data`` downloadable once from the wizard; return its link path."""
        ...


@dataclass
class FlowContext:
    """Everything a phase may need beyond the state and ``ui``. Built by the daemon;
    workstreams read it in their ``phase_set.phases(ctx)`` (see ``PHASE_PROVIDERS``)."""

    host: Host
    home: SelfmcpHome
    installer_version: str
    ssh_password: SecretStr | None = None  # only from --password-stdin, memory only
    ssh_key_path: Path | None = None
    reset_host_key: bool = False
    bundle_dir: Path | None = None  # compose files (cloud upload / local compose)
    app_image: str | None = None
    vaultd_image: str | None = None  # Local mode (ADR 0073 #2)
    server_state: ServerStateStore | None = None
    setup_token: SetupTokenSource | None = None
    kit: KitMemory = field(default_factory=KitMemory)
    downloads: DownloadSink | None = None
    wizard_url: Callable[[], str] | None = None  # mints a fresh one-time wizard link
    wizard_sessions: Callable[[], int] | None = None  # browsers that opened the wizard
    # Saves progress made inside a running phase; set by the daemon (see Daemon.checkpoint)
    checkpoint: Callable[[InstallState], None] | None = None
    # The server's installer API and the owner session source (ADR 0067). Unset in a real
    # run: ``upload.runtime.Runtime`` builds the HTTP client for the canonical URL and the
    # wizard sign-in on first use (ADR 0071); tests and the e2e may set either.
    api: InstallerApi | None = None
    owner_session: OwnerSessionSource | None = None
    extra: dict[str, Any] = field(default_factory=dict)


# Packages that contribute phases through ``<pkg>.phase_set.phases(ctx) -> [Phase]``.
PHASE_PROVIDERS: tuple[str, ...] = ("provision", "scan", "filter", "upload", "clients",
                                    "trash")


def collect_phases(ctx: FlowContext, mode: str, *,
                   providers: Sequence[str] = PHASE_PROVIDERS) -> list[Phase]:
    """The phase set for this run: this workstream's own phases (wizard, owner, recovery
    kit; local preflight + provision in local mode) plus every provider that is present.
    An absent provider means its phases are missing, so ``run`` records
    ``FAILED: <phase>: phase not available`` instead of reporting ``DONE``."""
    from selfmcp_installer.wizard.phases import wizard_phases

    found: dict[PhaseId, Phase] = {}
    for pkg in providers:
        name = f"selfmcp_installer.{pkg}.phase_set"
        try:
            mod = importlib.import_module(name)
        except ModuleNotFoundError as e:
            if e.name in (name, f"selfmcp_installer.{pkg}"):
                continue
            raise
        for ph in mod.phases(ctx):
            found[ph.id] = ph
    if mode == "local":
        from selfmcp_installer.localmode.phases import local_phases

        for ph in local_phases(ctx):
            found[ph.id] = ph
    for ph in wizard_phases(ctx):
        found[ph.id] = ph
    return [found[p] for p in PHASE_ORDER if p in found]


# ---------------------------------------------------------------------- daemon


class RunBridge:
    """Wraps the wizard so the saved state says what the install waits for: while a form
    is open or ``needs_user`` waits, ``status`` prints ``NEEDS_USER: <instruction>``."""

    def __init__(self, inner: WizardBridge, daemon: Daemon) -> None:
        self.inner, self.daemon = inner, daemon

    async def ask(self, form: Form) -> Answers:
        self.daemon.waiting(form.phase, f"finish the step \"{form.title}\" in the SelfMCP "
                            "installer window in your browser (closed it? run: "
                            "selfmcp-install resume)")
        try:
            return await self.inner.ask(form)
        finally:
            self.daemon.waiting(form.phase, None)

    def progress(self, line: str) -> None:
        self.daemon.home.log(line)
        self.inner.progress(line)

    def show_meter(self, meter: Any) -> None:
        show = getattr(self.inner, "show_meter", None)
        if callable(show):
            show(meter)

    def problem(self, *, item: str, reason: str, fix: str) -> None:
        """One item did not work: recorded, listed at the end; the install goes on."""
        self.daemon.add_problem(item=item, reason=reason, fix=fix)
        self.inner.progress(f"Not done: {item} ({reason})")

    async def needs_user(self, msg: str) -> None:
        phase = self.daemon.current_phase or "preflight"
        self.daemon.waiting(phase, msg)
        try:
            await self.inner.needs_user(msg)
            await self.daemon.wait_retry()
        finally:
            self.daemon.waiting(phase, None)


class Daemon:
    """One install run. ``run`` returns when the install is DONE or after ``idle_limit``
    seconds of waiting for the owner (``resume`` starts a new daemon later)."""

    def __init__(self, ctx: FlowContext, ui: WizardBridge, phases: Sequence[Phase], *,
                 retry_signal: asyncio.Event | None = None, poll: float = 1.0,
                 idle_limit: float = 24 * 3600,
                 on_reopen: Callable[[], Awaitable[None]] | None = None) -> None:
        self.ctx, self.home = ctx, ctx.home
        self.phases = list(phases)
        self.ui = RunBridge(ui, self)
        self.retry_signal = retry_signal or asyncio.Event()
        self.poll, self.idle_limit = poll, idle_limit
        self.on_reopen = on_reopen
        self.state: InstallState | None = None
        self.current_phase: PhaseId | None = None
        self._checkpoint: InstallState | None = None
        self.skip_signal = asyncio.Event()
        self.paused: PhaseId | None = None  # a phase stopped and waits for Retry or Skip
        self._problems: ProblemLog | None = None
        self._phase_problems = 0
        ctx.checkpoint = self.checkpoint
        # The installer API's sign-in asks the owner through the running daemon's wizard,
        # on the phase that needed it (ADR 0071).
        ctx.extra.setdefault("ui", self.ui)
        ctx.extra.setdefault("current_phase", lambda: self.current_phase)

    # -- saving -----------------------------------------------------------------

    def save(self, state: InstallState) -> None:
        self.state = state
        self.home.save(state)

    async def push(self, state: InstallState) -> None:
        if self.ctx.server_state is None:
            return
        try:
            await self.ctx.server_state.push(state.server_copy())
        except Exception as e:
            self.home.log(f"server copy not saved yet: {type(e).__name__}")

    def checkpoint(self, state: InstallState) -> None:
        """A phase saves what it already finished (e.g. the owner's confirmed recovery
        phrase). If the phase then stops on ``NEEDS_USER``/``FAILED``, ``step`` returns
        the state from before the run; ``_pass`` keeps the checkpoint instead."""
        self._checkpoint = state
        self.save(state)

    def _keep_checkpoint(self, pid: PhaseId, result: InstallState) -> InstallState:
        cp, self._checkpoint = self._checkpoint, None
        if cp is None or result.phases[pid].status in FINISHED:
            return result
        return cp.touch(phases={**cp.phases, pid: result.phases[pid]})

    def waiting(self, phase: PhaseId, msg: str | None) -> None:
        """Overlay ``needs_user`` (msg) or back to ``running`` (None) on the saved copy."""
        if self.state is None:
            return
        status = "needs_user" if msg else "running"
        self.save(self.state.with_phase(phase, status=status,
                                        message=mask_secrets(msg) if msg else None))

    # -- resume -----------------------------------------------------------------

    async def resume_state(self, local: InstallState) -> InstallState:
        """O14: the server copy wins when it exists and is reachable."""
        if self.ctx.server_state is None:
            return local
        try:
            server = await self.ctx.server_state.pull()
        except Exception as e:
            self.home.log(f"server copy not reachable, using the local copy: "
                          f"{type(e).__name__}")
            return local
        if not server or str(server.get("install_id")) != str(local.install_id):
            return local
        return merge_server_copy(server, local)

    # -- the run ---------------------------------------------------------------

    async def run(self, state: InstallState) -> InstallState:
        state = await self.resume_state(state)
        self.save(state)
        self._problems = ProblemLog(self.home.root, str(state.install_id))
        by_id = {p.id: p for p in self.phases}
        while True:
            state = await self._pass(state, by_id)
            self.save(state)
            await self.push(state)
            if state.done:
                self.home.log("DONE")
                self._summary(state)
                await self._sign_out()
                return state
            self.home.log(status_line(state))
            self.paused = state.current()
            self._skip_wanted = False
            try:
                if not await self.wait_retry():
                    self.home.log("stopped waiting for the owner; run resume to continue")
                    return state
            finally:
                paused, self.paused = self.paused, None
            if self._skip_wanted and paused is not None and self.skippable(paused):
                state = self._skip(state, paused)
                self.save(state)
                await self.push(state)
                continue
            self.home.log("retry")

    # -- problems and skipping ----------------------------------------------------

    _skip_wanted = False

    def add_problem(self, *, item: str, reason: str, fix: str = RUN_LATER) -> None:
        """One item did not work (``progress.report_problem``): kept for the last screen
        and counted on the phase, so ``resume --retry-problems`` runs it again."""
        self._phase_problems += 1
        self.home.log(f"problem: {item}: {reason}")
        if self._problems is None:
            return
        try:
            self._problems.add(item, reason, fix, phase=self.current_phase or "")
        except OSError as e:
            self.home.log(f"problem not saved ({type(e).__name__})")

    def problems(self) -> list[Problem]:
        return self._problems.all() if self._problems is not None else []

    def skippable(self, pid: PhaseId | None) -> bool:
        """A paused phase may be skipped when the steps after it can do without it."""
        return pid is not None and pid not in ESSENTIAL

    def can_skip(self) -> bool:
        return self.skippable(self.paused)

    def request_skip(self) -> None:
        """The wizard's "Skip this step" (call it on the daemon's loop)."""
        if self.paused is not None and self.skippable(self.paused):
            self._skip_wanted = True
            self.retry_signal.set()

    def _skip(self, state: InstallState, pid: PhaseId) -> InstallState:
        from selfmcp_installer.wizard.stages import stage_name

        why = state.phases[pid].message or "it stopped"
        self.current_phase = pid
        self.add_problem(item=f"Step skipped: {stage_name(pid)}", reason=why)
        self.current_phase = None
        self.home.log(f"{pid}: skipped by the owner")
        return self._with_problems(state.with_phase(
            pid, status="skipped", message=_short(f"skipped by you: {why}")), pid, 1)

    def _with_problems(self, state: InstallState, pid: PhaseId, n: int) -> InstallState:
        """Count the problems on the phase record (``resume --retry-problems``)."""
        if n <= 0:
            return state
        rec = state.phases[pid]
        old = rec.detail.get(PROBLEMS_KEY)
        total = (old if isinstance(old, int) else 0) + n
        return state.with_phase(pid, detail={**rec.detail, PROBLEMS_KEY: total})

    def _crashed(self, before: InstallState, pid: PhaseId, e: Exception) -> InstallState:
        """An unexpected error in a phase: never a dead process. A step the later ones
        need pauses (Retry); any other is skipped, recorded and the install goes on."""
        from selfmcp_installer.wizard.stages import stage_name

        what = _short(f"unexpected error ({type(e).__name__}: {mask_secrets(str(e))})")
        self.home.log(f"{pid}: {what}")
        if pid in ESSENTIAL:
            return _safe_phase(before, pid, status="failed", message=what)
        self.add_problem(item=f"Step not finished: {stage_name(pid)}", reason=what)
        return _safe_phase(before, pid, status="skipped",
                           message=_short(f"skipped after an error: {what}"))

    def _summary(self, state: InstallState) -> None:
        """The last screen and ``~/.selfmcp/summary.md`` (ADR 0103)."""
        from selfmcp_installer.summary import SUMMARY_NAME, write_summary

        try:
            lines = write_summary(state, self.home.root)
        except Exception as e:  # never turn a finished install into a failure
            self.home.log(f"summary skipped ({type(e).__name__})")
            return
        show = getattr(self.ui, "show_summary", None)
        if callable(show):
            show(lines)
        self.home.log(f"summary written to {self.home.root / SUMMARY_NAME}")

    async def _sign_out(self) -> None:
        """The install is done: end the installer's owner session on the server
        (ADR 0072), so a copied session value stops working at once."""
        rt = self.ctx.extra.get("runtime")
        sess = getattr(rt, "_session", None)
        out = getattr(self.ctx.api, "sign_out", None)
        if sess is None or not callable(out):
            return
        try:
            await out(sess)
        except Exception as e:  # never turn a finished install into a failure
            self.home.log(f"sign-out skipped ({type(e).__name__})")

    async def _pass(self, state: InstallState, by_id: Mapping[PhaseId, Phase]) -> InstallState:
        for pid in PHASE_ORDER:
            if state.phases[pid].status in FINISHED:
                continue
            if pid in state.skipped_for_mode():  # e.g. ssh in local mode: no phase needed
                state = state.with_phase(pid, status="skipped", message=None)
                continue
            phase = by_id.get(pid)
            if phase is None:
                return state.with_phase(pid, status="failed", message="phase not available")
            self.current_phase = pid
            self.save(state)
            self._checkpoint = None
            self._phase_problems = 0
            show = getattr(self.ui, "show_meter", None)
            if callable(show):
                show(None)  # the last phase's meter is not this one's
            before = state
            try:
                state = await step(phase, state, self.ui)
            except ValidationError:
                # a phase message or result held something secret-shaped: the state
                # refuses it (ADR 0061 #3); record a plain failure instead of crashing
                self.home.log(f"{pid}: result refused by the state checks")
                state = before.with_phase(
                    pid, status="failed", message="the step produced data that looked like "
                    "a secret and was not saved; run resume to try again")
            except Exception as e:
                state = self._crashed(before, pid, e)
            state = self._keep_checkpoint(pid, state)
            state = self._with_problems(state, pid, self._phase_problems)
            self._phase_problems = 0
            self.save(state)
            await self.push(state)
            self.current_phase = None
            if state.phases[pid].status not in FINISHED:
                return state
        return state

    async def wait_retry(self) -> bool:
        """Wait for Retry in the wizard or ``resume``; also serves ``reopen`` requests.
        False after ``idle_limit``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.idle_limit
        self.retry_signal.clear()
        while loop.time() < deadline:
            if self.home.take_request(REOPEN) and self.on_reopen is not None:
                await self.on_reopen()
            if self.home.take_request(RETRY) or self.retry_signal.is_set():
                self.retry_signal.clear()
                return True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.retry_signal.wait(), self.poll)
        return False


# ---------------------------------------------------------------------- spawning


def spawn_daemon(home: SelfmcpHome, *, password: SecretStr | None = None,
                 extra_args: Sequence[str] = (),
                 popen: Callable[..., Any] = subprocess.Popen) -> int:
    """Start the daemon detached; the SSH password (if any) goes through its stdin pipe,
    never through argv, env or a file. Returns the pid."""
    argv = home.host.daemon_argv(home.root, *extra_args,
                                 *(["--password-stdin"] if password else []))
    log = home.root / "daemon.out"
    with log.open("ab") as out:
        proc = popen(argv, stdin=subprocess.PIPE if password else subprocess.DEVNULL,
                     stdout=out, stderr=out, cwd=str(home.root),
                     **home.host.detach_kwargs())
    if password is not None:
        assert proc.stdin is not None
        proc.stdin.write(password.get_secret_value().encode("utf-8") + b"\n")
        proc.stdin.close()
    home.write_pid(int(proc.pid))
    return int(proc.pid)


# ---------------------------------------------------------------------- entry


def installer_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("selfmcp-installer")
    except PackageNotFoundError:  # pragma: no cover - source tree without metadata
        return "0.0.0"


def _args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="selfmcp_installer.daemon")
    p.add_argument("--home", type=Path, required=True)
    p.add_argument("--password-stdin", action="store_true")
    p.add_argument("--ssh-key", type=Path)
    p.add_argument("--reset-host-key", action="store_true")
    p.add_argument("--bundle-dir", type=Path)
    p.add_argument("--app-image")
    p.add_argument("--vaultd-image")
    p.add_argument("--provision-settings", type=Path)
    p.add_argument("--release-feed")
    p.add_argument("--release-channel", choices=("alpha", "stable"))
    p.add_argument("--no-browser", action="store_true")
    return p.parse_args(argv)


async def serve(ctx: FlowContext, *, open_browser: bool = True) -> InstallState | None:
    """The real daemon: the web wizard + the phase loop until DONE or idle."""
    from selfmcp_installer.wizard.server import WebWizard

    state = ctx.home.load()
    if state is None:
        ctx.home.log("no install state; nothing to do")
        return None
    retry = asyncio.Event()
    loop = asyncio.get_running_loop()
    holder: dict[str, Daemon] = {}

    def on_skip() -> None:
        d = holder.get("daemon")
        if d is not None:
            d.request_skip()

    # the web server answers from its own thread: hand its signals to this loop
    def retry_soon() -> None:
        loop.call_soon_threadsafe(retry.set)

    def skip_soon() -> None:
        loop.call_soon_threadsafe(on_skip)

    web = WebWizard(on_retry=retry_soon, on_skip=skip_soon)
    await web.start()
    ctx.downloads = web
    ctx.wizard_url = web.mint_url
    ctx.wizard_sessions = lambda: web.sessions

    from selfmcp_installer.wizard.phases import show_link

    here = state.target.on_server

    async def reopen() -> None:
        show_link(ctx, web.mint_url(), here)

    async def serve_reopen() -> None:
        """On the server itself, `resume` asks for a fresh link at any time (the owner
        reaches the window through a tunnel; ADR 0107), not only between phases."""
        while True:
            await asyncio.sleep(1.0)
            if ctx.home.take_request(REOPEN):
                await reopen()

    phases = collect_phases(ctx, state.target.mode)
    daemon = Daemon(ctx, web, phases, retry_signal=retry, on_reopen=reopen)
    holder["daemon"] = daemon
    web.status = lambda: status_line(daemon.state) if daemon.state is not None else ""
    web.state = lambda: daemon.state
    web.problems = daemon.problems
    web.can_skip = daemon.can_skip
    poller = asyncio.create_task(serve_reopen()) if here else None
    crashed = False
    try:
        if (open_browser or here) and not state.done and \
                state.phases["wizard"].status in FINISHED:
            await reopen()  # resumed past phase 2: the owner needs a fresh window
        try:
            return await daemon.run(state)
        except Exception as e:
            crashed = True
            ctx.home.log(f"installer error: {type(e).__name__}: {mask_secrets(str(e))}")
            await web.needs_user("The installer hit an unexpected error and stopped. Run "
                                 "selfmcp-install resume to continue where it stopped "
                                 "(details: ~/.selfmcp/install.log).")
            return daemon.state
    finally:
        if poller is not None:
            poller.cancel()
        # the summary page stays up a while (it is also in ~/.selfmcp/summary.md)
        shown = (daemon.state is not None and daemon.state.done) or crashed
        await web.finish(grace=300.0 if shown else 0.0)


def main(argv: Sequence[str] | None = None) -> int:
    a = _args(argv)
    host = Host.current()
    home = SelfmcpHome.of(host, a.home)
    password = None
    if a.password_stdin:
        line = sys.stdin.readline().rstrip("\r\n")
        password = SecretStr(line) if line else None
    ctx = FlowContext(host=host, home=home, installer_version=installer_version(),
                      ssh_password=password, ssh_key_path=a.ssh_key,
                      reset_host_key=a.reset_host_key, bundle_dir=a.bundle_dir,
                      app_image=a.app_image, vaultd_image=a.vaultd_image)
    if a.provision_settings is not None:
        from selfmcp_installer.provision.config import load_settings

        ctx.extra["provision"] = load_settings(a.provision_settings)
    for key in ("release_feed", "release_channel"):  # flags win over the settings file
        if getattr(a, key) is not None:
            ctx.extra.setdefault("provision", {})[key] = getattr(a, key)
    home.write_pid(os.getpid())
    try:
        asyncio.run(serve(ctx, open_browser=not a.no_browser))
    except Exception as e:
        home.log(f"daemon crashed: {type(e).__name__}: {e}")
        raise
    return 0


if __name__ == "__main__":  # pragma: no cover - spawned process
    raise SystemExit(main())

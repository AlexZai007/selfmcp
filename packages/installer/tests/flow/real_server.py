"""A whole install through the daemon against a real SelfMCP server (ADR 0071).

Shared by ``test_whole_install_server.py`` (the app in this process, fakes behind it) and
``tests/e2e/install/test_install_real_server.py`` (the provisioned fake VPS over TLS). The
server side is never faked here: the owner phase talks to ``/setup/api/*`` with the setup
token, phases 8-12 build ``HttpInstallerApi`` themselves from the canonical URL and sign
in through the wizard with the owner password and a fresh authenticator code.

The only stand-in is the AI client of the "verify" screen: ``Caller`` makes the ``status``
call a client would make after its login (``call`` decides how: a real MCP request on the
fake VPS, a call-log record in process).

``local=True`` (``tests/e2e/install/test_install_local.py``, ADR 0073 #2): Local mode on
this machine's Docker with ``host``; every phase runs for real (preflight and provision
start the stack), the setup token comes from the app container, and the "verify" screen
calls with the static token the installer wrote into that client's config.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyotp
from pydantic import SecretStr
from wizard_fakes import GOOD_PASSWORD, PhraseMemory, mac_host, windows_host
from wsmigrate_fakes import FolderTrash, RecordingRunner, repo_catalog

from selfmcp_installer.contracts import Answers, Form
from selfmcp_installer.daemon import Daemon, FlowContext, Host, SelfmcpHome, collect_phases
from selfmcp_installer.testing import FakeWizard, ScriptedPhase, materialize, new_state
from selfmcp_installer.trash.recycle import MacTrashProbe
from selfmcp_installer.upload.runtime import Runtime

CLIENTS = ("claude_code", "claude_desktop", "cursor", "codex", "opencode")
# (issued token, client) -> None: one ``status`` call through that client's connection
Call = Callable[[Any, str], Awaitable[None]]


class Totp:
    """The owner's authenticator app: reads the setup key from the wizard's form and
    hands out codes, never one whose 30-second step was used before (the server refuses
    a spent step), waiting for the next step when it must."""

    def __init__(self) -> None:
        self.totp: pyotp.TOTP | None = None
        self.last = -1

    def enrol(self, form: Form) -> Answers:
        key = str(form.field("setup_key").default or "").replace(" ", "")
        self.totp = pyotp.TOTP(key)
        return Answers(form.id, {"code": self.code()})

    def code(self) -> str:
        """The server accepts the current step and its neighbours, once each."""
        assert self.totp is not None, "no authenticator enrolled yet"
        step = max(int(time.time()) // 30, self.last + 1)
        if step > int(time.time()) // 30 + 1:
            time.sleep(step * 30 - 30 - time.time() + 0.5)
        self.last = step
        return self.totp.at(step * 30)


class _Wizard(FakeWizard):
    """Unscripted cleanup screens pick "trash" (the server's gates must still hold); the
    filter review keeps its defaults. ``later`` answers are coroutines (they call the
    server)."""

    def __init__(self, answers: dict[str, Any],
                 later: dict[str, Callable[[Form], Awaitable[Answers]]]) -> None:
        super().__init__(answers=answers)
        self.later = later

    async def ask(self, form: Form) -> Answers:
        if form.id in self.later:
            from selfmcp_installer.contracts.ui import validate_answers

            self.asked.append(form)
            return validate_answers(form, await self.later[form.id](form))
        if form.id not in self.answers:
            if form.id.startswith("cleanup."):
                choice = "trash" if any(c.value == "trash" for f in form.fields
                                        for c in f.choices) else "keep"
                self.asked.append(form)
                return Answers(form.id, {"choice": choice})
            if form.id == "filter.review":
                self.asked.append(form)
                return Answers(form.id, {})
        return await super().ask(form)


class _NoneRunning:
    def running(self, client: str) -> bool:
        return False


async def _noop(_s: float) -> None:
    return None


class RealServerWorld:
    def __init__(self, os_name: str, tmp_path: Path, *, url: str,
                 setup_token: Callable[[], Awaitable[SecretStr]] | None,
                 http_client: Callable[[], Any], call: Call,
                 poll_sleep: Callable[[float], Awaitable[None]] = _noop,
                 local: bool = False,
                 host: Callable[[Path], Host] | None = None) -> None:
        self.fx = materialize(os_name, tmp_path / "fx")  # type: ignore[arg-type]
        self.os, self.url, self.call, self.local = os_name, url, call, local
        self.totp = Totp()
        self.trash = FolderTrash(tmp_path / "Trash")
        self.runner = RecordingRunner()
        host = (host or (windows_host if os_name == "windows" else mac_host))(self.fx.home)
        home = SelfmcpHome.of(host)
        home.ensure()
        self.kit: dict[str, bytes] = {}
        world = self

        class Sink:
            def offer(self, filename: str, data: bytes, media_type: str) -> str:
                world.kit[filename] = data
                return "/download/kit"

        self.ctx = FlowContext(host=host, home=home, installer_version="0.1.0.dev0",
                               downloads=Sink(), setup_token=setup_token)
        self.ctx.extra.update({
            "env": self.fx.env, "runner": self.runner, "probe": _NoneRunning(),
            "catalog": repo_catalog(), "trash_backend": self.trash,
            "trash_probe": MacTrashProbe(), "ocr_loader": lambda _n: None, "uv_path": None,
            "http_client": http_client,
            "clients_options": {"poll_attempts": 20, "sleep": poll_sleep}})
        self.mcp_json = {p: p.read_bytes() for p in self.fx.home.rglob(".mcp.json")}
        log = home.log_path
        self.log_before = log.read_text() if log.is_file() else ""  # fixture's own lines

    # ------------------------------------------------------------ wizard script

    def _signin(self, form: Form) -> Answers:
        return Answers(form.id, {"code": self.totp.code()},
                       {"password": SecretStr(GOOD_PASSWORD)})

    def local_token(self, client: str) -> Any:
        """The static token the installer wrote into this client's ``self`` entry."""
        import re
        from types import SimpleNamespace

        from selfmcp_installer.clients.configs import SELF, config_files, read_entries

        for cf in config_files(self.os, self.fx.env):  # type: ignore[arg-type]
            if cf.client != client:
                continue
            for e in read_entries(cf):
                if e.name != SELF or e.project is not None:
                    continue
                headers = dict(e.body.get("headers") or e.body.get("http_headers") or {})
                got = re.fullmatch(r"Bearer (\S+)", str(headers.get("Authorization", "")))
                if got:
                    return SimpleNamespace(token=SecretStr(got.group(1)))
        raise AssertionError(f"no self entry with a token for {client}")

    async def _verify(self, form: Form) -> Answers:
        client = form.id.split(".")[1]
        if self.local:
            # the client calls with the device-bound token written into its config
            await self.call(self.local_token(client), client)
        elif client != "claude_desktop":  # claude.ai needs a real account: not here
            api, owner = await Runtime.of(self.ctx).server()
            st = self.ctx.home.load()
            assert st is not None and st.upload is not None and st.upload.device_id
            dev = st.upload.device_id
            tok = await api.issue_token(owner, device_id=dev, purpose="local_client",
                                        client=client)  # type: ignore[arg-type]
            await self.call(tok, client)
        return Answers(form.id, {"done": True})

    def wizard(self) -> FakeWizard:
        mem = PhraseMemory()
        pw = SecretStr(GOOD_PASSWORD)
        answers: dict[str, Any] = {
            "owner.password": {"password_kind": "simple", "password": pw,
                               "password_repeat": pw},
            "owner.recovery": mem.shown, "owner.recovery_check": mem.retype,
            "owner.passkeys": {"next": "skip"},
            "owner.totp": self.totp.enrol,
            "owner.statistics": {"statistics": "off"},
            "owner.backup": {"target": "s3"},
            "owner.backup_s3": {"bucket": "notes-backup", "access_key_id": "AKEXAMPLEID",
                                "secret_access_key": SecretStr("s" + "x" * 39)},
            "upload.signin": self._signin,
            "recovery_kit.save": {"saved": True},
            "scan.choices": {"memory": "move"},  # default keep: tests/scan
            "upload.device": {"name": "test-computer"},
            "upload.placement": {},  # keep every suggestion (ADR 0085)
            "connectors.review": {"done": True},
            "clients.helper": {"helper": "no"},
        }
        later = {}
        for c in CLIENTS:
            answers[f"clients.{c}.login"] = {"signin": "signed_in"}
            later[f"clients.{c}.verify"] = self._verify
            answers[f"clients.{c}.retry"] = {"next": "skip"}
        return _Wizard(answers, later)

    async def run(self, budget: float = 600) -> Any:
        if self.local:
            phases = collect_phases(self.ctx, "local")
            st = new_state(self.os, mode="local")  # type: ignore[arg-type]
            self.ctx.home.save(st)
            self.wiz = self.wizard()
            return await asyncio.wait_for(
                Daemon(self.ctx, self.wiz, phases, poll=0.05, idle_limit=0.5).run(st),
                budget)
        mine = collect_phases(self.ctx, "cloud")
        scripted = [ScriptedPhase(p) for p in ("preflight", "ssh", "provision")]
        provided = [p for p in mine if p.id not in ("preflight", "ssh", "provision")]
        st = new_state(self.os)  # type: ignore[arg-type]
        st = st.touch(target=st.target.model_copy(update={"canonical_url": self.url}))
        self.ctx.home.save(st)
        self.wiz = self.wizard()
        return await asyncio.wait_for(
            Daemon(self.ctx, self.wiz, [*scripted, *provided], poll=0.01,
                   idle_limit=0.1).run(st), budget)


def now() -> datetime:
    return datetime.now(UTC)

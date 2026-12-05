"""ADR 0100: anything a local client config sets works through ``self``. A mail-like MCP
that reads a JSON config file with two accounts and a password, pasted the way Claude Code
lists it (a local file path in args) plus the file's content: both accounts work, the file
is in the vault (never in the draft, the instance config, the audit or a log), copies have
their own files, args/env are editable, the data folder can be cleared.

The orchestrator API and the bridge are fakes here; the real container path (the bridge
writes the file read-only, the MCP reads it) is ``tests/integration/runners``."""

from __future__ import annotations

import base64
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest
import selfmcp_connectors_test_support as S

from selfmcp_core.clock import FrozenClock
from selfmcp_core.connectors import runconf as RC
from selfmcp_core.scrub import default_scrubber
from selfmcp_core.testing.fakes import principal
from selfmcp_orchestrator.client import OrchestratorError
from selfmcp_orchestrator.models import InstallResult, RunnerStatus
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.front import ConnectorFront
from selfmcp_server.connectors.module import ConnectorModule, real_infer, real_parse_manifest
from selfmcp_server.connectors.pkgmeta import PackageMeta
from selfmcp_server.connectors.runsettings import Change
from selfmcp_server.modules.permissions import Permissions, Policy

pytestmark = pytest.mark.m2a

PASSWORD = "-".join(["pw", "Zq81vLx0aTe9mKc3"])  # built: no literal
OTHER = "pw-Hh27sNd4pQw8vBr6"
ENTRY = json.dumps({"mcpServers": {"fakemail": {
    "command": "uvx", "args": ["fake-mail-mcp", "--config",
                               "/Users/someone/.config/fakemail/accounts.json"]}}})
ACCOUNTS = json.dumps({"accounts": [
    {"name": "work", "imap_host": "imap.work.example", "user": "me@work.example",
     "password": PASSWORD},
    {"name": "home", "imap_host": "imap.home.example", "user": "me@home.example",
     "password": "-".join(["pw", "Ty55kJm2cXz7wQe1"])}]})


class Api:
    """Orchestrator API stand-in that keeps the last run spec per instance."""

    def __init__(self) -> None:
        self.specs: dict[str, Any] = {}
        self.by_token: dict[str, Any] = {}
        self.runners: dict[str, RunnerStatus] = {}
        self.cleared: list[str] = []
        self.scrubbed: dict[str, list[str]] = {}
        self.n = 0

    def _run(self, spec: Any) -> RunnerStatus:
        self.n += 1
        st = RunnerStatus(instance=spec.instance, connector=spec.connector, mode=spec.mode,
                          state="running", socket=f"{spec.instance}/b.sock",
                          app_token=f"tok{self.n}")
        self.runners[spec.instance], self.specs[spec.instance] = st, spec
        self.by_token[st.app_token] = spec
        return st

    async def install(self, spec: Any) -> InstallResult:
        return InstallResult(id="i", state="done", connector=spec.connector, kind=spec.kind,
                             artifact="ab" * 8, pin=f"{spec.kind}:{spec.identifier}",
                             launcher="fake-mail-mcp")

    async def start(self, spec: Any) -> RunnerStatus:
        return self._run(spec)

    async def ensure(self, spec: Any) -> RunnerStatus:
        cur = self.runners.get(spec.instance)
        if cur is not None:
            if self.specs[spec.instance] != spec:
                raise OrchestratorError(409, "conflict", "different spec")
            return cur
        return self._run(spec)

    async def restart(self, spec: Any) -> RunnerStatus:
        return self._run(spec)

    async def stop(self, instance: str) -> RunnerStatus:
        st = self.runners.pop(instance, None)
        if st is None:
            raise OrchestratorError(404, "not_found", "no runner")
        return st

    async def status(self, instance: str) -> RunnerStatus:
        if instance not in self.runners:
            raise OrchestratorError(404, "not_found", "no runner")
        return self.runners[instance]

    async def register_scrub(self, instance: str, values: list[str],
                             ttl_s: float | None = None) -> None:
        self.scrubbed[instance] = list(values)

    async def volume_usage(self, instance: str, name: str) -> int:
        if instance in self.cleared:
            raise OrchestratorError(404, "not_found", "no volume")
        return 4096

    async def clear_volume(self, instance: str, name: str) -> dict[str, Any]:
        self.cleared.append(instance)
        return {"verified": True, "trash": f"trash/1/{instance}-{name}"}


class Bridge:
    """The fake MCP: ``accounts`` reads the file named by ``--config`` from the run spec,
    the way the real one reads ``/config/accounts.json`` in its container."""

    def __init__(self, api: Api) -> None:
        self.api = api

    async def health(self, socket_rel: str, token: str) -> dict[str, Any]:
        return {"ok": True}

    async def rpc(self, socket_rel: str, token: str, message: dict[str, Any],
                  timeout_s: float | None = None) -> Any:
        method, mid = message.get("method", ""), message.get("id")
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": mid, "result": {"capabilities": {}}}
        if method.startswith("notifications/"):
            return None
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": [
                {"name": "accounts", "description": "List mail accounts",
                 "inputSchema": {"type": "object"}}]}}
        spec = self.api.by_token[token]
        cmd = list(spec.command)
        path = cmd[cmd.index("--config") + 1]
        files = {f.path: base64.b64decode(f.content_b64).decode() for f in spec.files}
        accounts = json.loads(files[path])["accounts"]
        text = ", ".join(f"{a['name']}:{'ok' if a.get('password') else 'no password'}"
                         for a in accounts)
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": text}]}}

    async def events(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {"events": [], "next": 0, "dropped": 0}

    async def secret_updates(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {"updates": [], "next": 0}


@pytest.fixture
def rig(tmp_path: Path, key: ServerKey, clock: FrozenClock) -> tuple[ConnectorModule, Api]:
    api = Api()
    mod = S.make_module(tmp_path, key, clock, None, runner_api=api, bridge_client=Bridge(api),
                        infer=real_infer(), parse_manifest=real_parse_manifest())

    async def lookup(kind: str, ident: str) -> PackageMeta:
        return PackageMeta("2.1.0", ())

    assert mod.review is not None
    mod.review.lookup = lookup
    mod.permissions = Permissions(None)  # full access (the default)
    return mod, api


async def _accounts(mod: ConnectorModule, iid: str) -> str:
    assert mod.runner is not None
    res = await mod.runner.call_tool(iid, "accounts", {})
    return str(res.content[0]["text"] if isinstance(res.content[0], dict)
               else res.content[0].text)


def test_a_config_file_path_in_args_becomes_a_mounted_file() -> None:
    from selfmcp_core.connectors.infer import infer

    inf = infer(ENTRY, "owner").single
    assert inf.outcome == "draft" and inf.draft is not None
    assert inf.draft["entrypoint"]["args"] == ["--config", "/config/accounts.json"]
    assert [f.public() for f in inf.files] == [{
        "local": "/Users/someone/.config/fakemail/accounts.json",
        "path": "/config/accounts.json", "where": "arg"}]
    env = infer('{"command":"npx","args":["-y","mail-mcp"],'
                '"env":{"MAIL_CONFIG":"~/mail/conf.yaml"}}', "owner").single
    assert env.draft is not None and [f.path for f in env.files] == ["/config/conf.yaml"]
    assert env.draft["config"]["properties"]["mail_config"]["default"] == "/config/conf.yaml"
    folder = infer('{"command":"npx","args":["-y","fs-mcp","/Users/someone/Documents"]}',
                   "owner").single
    assert folder.outcome == "device_capability"  # a folder stays on the computer


def test_secret_detection_inside_files() -> None:
    assert PASSWORD in RC.secret_values_in(ACCOUNTS)
    assert RC.secret_values_in('{"accounts":[{"name":"a","imap_host":"h"}]}') == []
    assert RC.secret_values_in("API_KEY=" + "sk-" + "abcdefghijklmnop12\nDEBUG=1\n") == [
        "sk-abcdefghijklmnop12"]


async def test_ai_moves_a_mail_mcp_with_its_config_file_in_one_call(rig, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    mod, api = rig
    front = ConnectorFront(mod)
    me = principal(connection_id=uuid.uuid4())
    # without the file: the AI is told to read it locally and send it in the same call
    out = await front.connect(ENTRY, principal=me, reason=None, channel="model")
    assert out.kind == "review" and "accounts.json" in out.message and "files=" in out.message
    out = await front.connect(ENTRY, principal=me, reason=None, channel="model", files=[
        {"path": "/Users/someone/.config/fakemail/accounts.json", "content": ACCOUNTS}])
    assert out.kind == "connected", out.message
    iid = "u_fake_mail"
    assert await _accounts(mod, iid) == "work:ok, home:ok"
    spec = api.specs[iid]
    assert list(spec.command) == ["fake-mail-mcp", "--config", "/config/accounts.json"]
    assert spec.home == RC.DATA_DIR and any(v.path == RC.DATA_DIR for v in spec.volumes)
    # the file is in the secret store bound to this MCP, nowhere else
    assert "file_accounts_json" in await mod.registry.bound_slots(iid)
    inst = await mod.registry.instance(iid)
    assert PASSWORD not in json.dumps(dict(inst.config))
    assert PASSWORD not in json.dumps([d.__dict__ for d in await mod.review.drafts.all()])
    assert PASSWORD not in json.dumps([r.detail for r in await mod.registry.audit_rows(iid)],
                                      default=str)
    assert PASSWORD in api.scrubbed[iid]  # the orchestrator scrubs it from runner logs
    assert PASSWORD not in default_scrubber.scrub(f"login failed for {PASSWORD}")
    assert PASSWORD not in caplog.text
    assert PASSWORD not in repr(spec)


async def test_copies_settings_and_data_folder(rig) -> None:
    mod, api = rig
    front = ConnectorFront(mod)
    me = principal(connection_id=uuid.uuid4())
    await front.connect(ENTRY, principal=me, reason=None, channel="model", files=[
        {"path": "accounts.json", "content": ACCOUNTS}])
    # another copy for a second set of accounts, with its own file, in one call
    second = json.dumps({"accounts": [{"name": "club", "password": OTHER}]})
    out = await front.manage("fake_mail", principal=me, action="copy", options={
        "name": "mail2", "files": [{"path": "/config/accounts.json", "content": second}]})
    assert out.kind == "done" and out.service == "mail2", out.message
    assert await _accounts(mod, "u_mail2") == "club:ok"
    assert await _accounts(mod, "u_fake_mail") == "work:ok, home:ok"
    # a copy without its own file says what it misses, in plain words
    out = await front.manage("fake_mail", principal=me, action="copy",
                             options={"name": "mail3"})
    assert "/config/accounts.json" in out.message
    with pytest.raises(Exception, match="no content yet"):
        await _accounts(mod, "u_mail3")
    # args and env after install; a token-looking value goes to the vault by itself
    rs = mod.run_settings
    out = await front.manage("fake_mail", principal=me, action="configure", options={
        "args": ["--config", "/config/accounts.json", "--verbose"],
        "env": {"MAIL_LOG": "debug", "MAIL_TOKEN": "_".join(["tok", "9fK2mQ7xLp3vR8sZ1wB4"])}})
    assert out.kind == "done", out.message
    await _accounts(mod, "u_fake_mail")
    spec = api.specs["u_fake_mail"]
    assert spec.command[-1] == "--verbose" and spec.env["MAIL_LOG"] == "debug"
    assert spec.secret_env["MAIL_TOKEN"] == "tok_9fK2mQ7xLp3vR8sZ1wB4"
    view = await rs.view("u_fake_mail")
    assert view["env"] == {"MAIL_LOG": "debug"} and view["secret_env"] == {"MAIL_TOKEN": True}
    # plain errors
    out = await front.manage("fake_mail", principal=me, action="configure",
                             options={"files": [{"path": "../etc/passwd", "content": "x"}]})
    assert out.kind == "refused" and "/config/" in out.message
    out = await front.manage("fake_mail", principal=me, action="configure",
                             options={"env": {"HOME": "/x"}})
    assert out.kind == "refused" and "set by SelfMCP" in out.message
    # data folder: size, then cleared into the trash
    assert await rs.data_usage("u_fake_mail") == 4096
    out = await front.manage("fake_mail", principal=me, action="clear_data")
    assert out.kind == "done" and "trash" in out.message
    assert await rs.data_usage("u_fake_mail") is None
    # under "ask" nothing changes and the values are not kept
    mod.permissions.set(Policy("strict"))
    out = await front.manage("fake_mail", principal=me, action="configure",
                             options={"env": {"MAIL_LOG": "info"}})
    assert out.kind == "approval"
    assert (await rs.view("u_fake_mail"))["env"] == {"MAIL_LOG": "debug"}


async def test_owner_adds_the_file_on_the_review_page(rig) -> None:
    mod, _api = rig
    assert mod.review is not None
    (d,) = await mod.review.paste(ENTRY, channel="owner")
    assert d.inference["files"][0]["path"] == "/config/accounts.json"
    inst = await mod.review.approve(d.id, files=[
        {"path": "/config/accounts.json", "content": ACCOUNTS}])
    assert inst.state == "ready"
    assert await _accounts(mod, inst.id) == "work:ok, home:ok"
    # a plain file stays readable on the MCP page; replacing it restarts with the new one
    await mod.run_settings.apply(inst.id, Change(files=[
        {"path": "/config/accounts.json",
         "content": '{"accounts":[{"name":"solo","password":""}]}'}]))
    view = await mod.run_settings.view(inst.id)
    assert view["files"][0]["secret"] is False and "solo" in view["files"][0]["content"]
    assert await _accounts(mod, inst.id) == "solo:no password"

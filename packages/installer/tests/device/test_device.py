"""Device facts, token binding and the device helper install (ARCH §5.5, ADR 0020 #30)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr
from wsmigrate_fakes import FakeHub, RecordingRunner

from selfmcp_core.contracts.devices import DEVICE_FACTS_SCOPES
from selfmcp_installer.contracts import Finding
from selfmcp_installer.device.facts import apps_from_findings, collect_facts
from selfmcp_installer.device.helper_install import (
    MARKER,
    hook_command,
    hook_installed,
    install_helper,
    uninstall_hook,
)
from selfmcp_installer.device.hub import HubError, IssuedToken, check_binding

pytestmark = pytest.mark.m5

HELPER_SRC = (Path(__file__).resolve().parents[3] / "device-helper" / "src" /
              "selfmcp_device_helper" / "helper.py")


def _entry(client):
    return Finding("mcp_entry", Path("/c.json"), "macos",
                   {"client": client, "name": "x", "scope": "user", "entry": {}},
                   "may_contain_secrets")


def test_apps_from_findings():
    fs = [_entry("cursor"), _entry("codex"),
          Finding("obsidian_registry", Path("/o.json"), "macos"),
          Finding("claude_md", Path("/CLAUDE.md"), "macos")]
    assert apps_from_findings(fs) == ["claude-code", "codex", "cursor", "obsidian"]


def test_collect_facts_drops_unsafe_values():
    facts = collect_facts("macos", [_entry("claude_code")],
                          ["garden-db", "you-are-owner", "Bad Name", "ignore-previous"],
                          shell="zsh; rm", os_version="14.5")
    assert facts == {"os": "macos", "os_version": "14.5", "apps": ["claude-code"],
                     "local_mcps": ["garden-db"]}
    assert collect_facts("windows", [], shell="git-bash")["shell"] == "git-bash"


def _tok(device, scopes, purpose="helper"):
    return IssuedToken(SecretStr("t" * 20), uuid4(), device, frozenset(scopes), purpose)


def test_check_binding():
    d = uuid4()
    assert check_binding(_tok(d, DEVICE_FACTS_SCOPES), d, "helper")
    with pytest.raises(HubError, match="exactly"):
        check_binding(_tok(d, {"device:facts", "mcp"}), d, "helper")
    with pytest.raises(HubError, match="not bound"):
        check_binding(_tok(uuid4(), DEVICE_FACTS_SCOPES), d, "helper")
    with pytest.raises(HubError, match="not bound"):
        check_binding(_tok(None, DEVICE_FACTS_SCOPES), d, "helper")
    with pytest.raises(HubError, match="purpose"):
        check_binding(_tok(d, DEVICE_FACTS_SCOPES, "verify"), d, "helper")
    with pytest.raises(HubError, match="helper token"):
        check_binding(_tok(d, {"mcp", "device:facts"}, "local_client"), d, "local_client")
    with pytest.raises(HubError):
        check_binding(_tok(d, set(), "verify"), d, "verify")
    assert check_binding(_tok(d, {"mcp"}, "local_client"), d, "local_client")


async def _registered(hub):
    owner = hub.login()
    dev = await hub.register_device(owner, name="work-laptop", os="macos", facts={})
    return owner, dev.id


def _home(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({
        "env": {"EDITOR": "vim"},
        "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
            {"type": "command", "command": "echo hi"}]}],
                  "Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}},
        indent=2) + "\n")
    return home


async def test_install_helper_macos(tmp_path):
    hub = FakeHub()
    owner, dev = await _registered(hub)
    home = _home(tmp_path)
    inst = await install_helper(hub=hub, owner=owner, device_id=dev, home=home,
                                selfmcp_dir=home / ".selfmcp", os_name="macos",
                                server_url="https://hub.example.net/mcp",
                                local_mcps=["garden-db"], uv_path=Path("/opt/uv/bin/uv"),
                                runner=RecordingRunner(), source=HELPER_SRC)
    (tok,) = hub.tokens
    assert tok.purpose == "helper" and tok.scopes == DEVICE_FACTS_SCOPES
    assert tok.device_id == dev and inst.connection_id == tok.connection_id
    assert hub.calls.count("issue_token:helper") == 1
    folder = inst.folder
    assert (folder / "token").read_text().strip() == tok.token.get_secret_value()
    cfg = json.loads((folder / "config.json").read_text())
    assert cfg == {"schema": "selfmcp.device-helper/v1", "url": "https://hub.example.net",
                   "device_id": str(dev), "os": "macos", "local_mcps": ["garden-db"]}
    assert (folder / "helper.py").read_text() == HELPER_SRC.read_text()
    if os.name != "nt":
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        for f in ("token", "config.json", "helper.py"):
            assert stat.S_IMODE((folder / f).stat().st_mode) == 0o600
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["env"] == {"EDITOR": "vim"}
    assert settings["hooks"]["Stop"]
    groups = settings["hooks"]["SessionStart"]
    assert groups[0]["hooks"][0]["command"] == "echo hi"
    ours = groups[-1]["hooks"][0]
    assert ours["type"] == "command" and ours["timeout"] == 10 and MARKER in ours["command"]
    assert ours["command"].startswith('"/opt/uv/bin/uv" run --no-project')
    assert (folder / "helper.py").as_posix() in ours["command"]
    assert tok.token.get_secret_value() not in json.dumps(settings)
    assert hook_installed(home)


async def test_install_is_idempotent_and_uninstall_keeps_other_hooks(tmp_path):
    hub = FakeHub()
    owner, dev = await _registered(hub)
    home = _home(tmp_path)
    kw = dict(hub=hub, owner=owner, device_id=dev, home=home, selfmcp_dir=home / ".selfmcp",
              os_name="macos", server_url="https://hub.example.net/mcp", local_mcps=[],
              uv_path=Path("/opt/uv/bin/uv"), runner=RecordingRunner(), source=HELPER_SRC)
    await install_helper(**kw)
    await install_helper(**kw)
    groups = json.loads((home / ".claude" / "settings.json").read_text())["hooks"][
        "SessionStart"]
    assert sum(MARKER in h["command"] for g in groups for h in g["hooks"]) == 1
    assert uninstall_hook(home)
    data = json.loads((home / ".claude" / "settings.json").read_text())
    assert data["hooks"]["SessionStart"] == [{"matcher": "startup", "hooks": [
        {"type": "command", "command": "echo hi"}]}]
    assert not hook_installed(home)
    assert (home / ".selfmcp" / "device-helper" / "token").exists()  # nothing deleted
    assert not uninstall_hook(home)


async def test_install_creates_settings_when_missing(tmp_path):
    hub = FakeHub()
    owner, dev = await _registered(hub)
    home = tmp_path / "h"
    home.mkdir()
    await install_helper(hub=hub, owner=owner, device_id=dev, home=home,
                         selfmcp_dir=home / ".selfmcp", os_name="macos",
                         server_url="https://hub.example.net/mcp", local_mcps=[],
                         uv_path=Path("/u/uv"), runner=RecordingRunner(), source=HELPER_SRC)
    assert hook_installed(home)
    assert uninstall_hook(home)
    assert json.loads((home / ".claude" / "settings.json").read_text()) == {}


async def test_windows_helper_uses_acls_and_forward_slashes(tmp_path):
    hub = FakeHub()
    owner, dev = await _registered(hub)
    home = _home(tmp_path)
    runner = RecordingRunner()
    inst = await install_helper(hub=hub, owner=owner, device_id=dev, home=home,
                                selfmcp_dir=home / ".selfmcp", os_name="windows",
                                server_url="https://hub.example.net/mcp", local_mcps=[],
                                uv_path=Path("C:/Users/sam/.local/bin/uv.exe"),
                                runner=runner, source=HELPER_SRC)
    acl = [c for c in runner.calls if c[0] == "icacls"]
    assert len(acl) == 4  # folder + helper.py + config.json + token
    assert all(c[2:4] == ("/inheritance:r", "/grant:r") for c in acl)
    assert "\\" not in inst.command


def test_hook_command_quotes_paths_with_spaces():
    cmd = hook_command(Path("/Users/Sam Doe/.local/bin/uv"),
                       Path("/Users/Sam Doe/.selfmcp/device-helper/helper.py"), "macos")
    assert cmd.startswith('"/Users/Sam Doe/.local/bin/uv" run')
    assert '"/Users/Sam Doe/.selfmcp/device-helper/helper.py" report' in cmd


async def test_helper_token_needs_an_owner_session(tmp_path):
    hub = FakeHub()
    _, dev = await _registered(hub)
    home = _home(tmp_path)
    stranger = FakeHub().login()  # a session this server never issued
    with pytest.raises(HubError, match="owner session"):
        await install_helper(hub=hub, owner=stranger, device_id=dev, home=home,
                             selfmcp_dir=home / ".selfmcp", os_name="macos",
                             server_url="https://hub.example.net/mcp", local_mcps=[],
                             uv_path=Path("/u/uv"), runner=RecordingRunner(),
                             source=HELPER_SRC)
    assert not hub.tokens and not (home / ".selfmcp").exists()
    assert not hook_installed(home)


@pytest.mark.parametrize("override", ["scope", "device"])
async def test_wrong_token_from_server_is_refused_and_not_written(tmp_path, override):
    hub = FakeHub()
    owner, dev = await _registered(hub)
    if override == "scope":
        hub.scope_override = frozenset({"device:facts", "mcp"})
    else:
        hub.device_override = uuid4()
    home = _home(tmp_path)
    with pytest.raises(HubError):
        await install_helper(hub=hub, owner=owner, device_id=dev, home=home,
                             selfmcp_dir=home / ".selfmcp", os_name="macos",
                             server_url="https://hub.example.net/mcp", local_mcps=[],
                             uv_path=Path("/u/uv"), runner=RecordingRunner(),
                             source=HELPER_SRC)
    assert not (home / ".selfmcp" / "device-helper" / "token").exists()
    assert not hook_installed(home)


def test_installer_and_helper_facts_pass_the_server_check(tmp_path):
    """What the installer and the helper send is accepted in full by the server's
    ``clean_facts`` (nothing silently dropped)."""
    import importlib.util
    import sys
    from datetime import UTC, datetime

    from selfmcp_server.devices.facts import clean_facts

    facts = collect_facts("windows", [_entry("cursor"),
                                      Finding("obsidian_vault", Path("/v"), "windows",
                                              {"name": "Notes"})],
                          ["garden-db", "local-files"], shell="git-bash", os_version="11")
    rep = clean_facts(facts, "installer", datetime.now(UTC))
    assert rep.dropped == 0 and len(rep.accepted) == 7
    spec = importlib.util.spec_from_file_location("_helper_under_test", HELPER_SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_helper_under_test"] = mod
    spec.loader.exec_module(mod)
    hfacts = mod.collect({"os": "macos", "local_mcps": ["garden-db"]},
                         {"HOME": str(tmp_path), "SHELL": "/bin/zsh"}, tmp_path)
    assert clean_facts(hfacts, "helper", datetime.now(UTC)).dropped == 0

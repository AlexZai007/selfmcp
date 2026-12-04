"""InstallState contract (ADR 0061)."""

import json

import pytest
from pydantic import ValidationError

from selfmcp_installer.contracts import (
    PHASE_ORDER,
    SCHEMA_VERSION,
    CleanupGroup,
    ClientRewrite,
    InstallState,
    StateError,
    StateTooNew,
    Target,
    dump_state,
    load_state,
    merge_server_copy,
)
from selfmcp_installer.contracts.state import MIGRATIONS, ScanSummary
from selfmcp_installer.testing import new_state
from selfmcp_installer.testing.planted import planted_value

pytestmark = pytest.mark.m5


def test_fresh_state_starts_at_preflight():
    s = new_state()
    assert list(s.phases) == list(PHASE_ORDER)
    assert s.current() == "preflight"
    assert not s.done
    assert s.version == SCHEMA_VERSION


def test_round_trip_and_alias():
    s = new_state("windows")
    raw = dump_state(s)
    assert json.loads(raw)["schema"] == "selfmcp.install-state"
    assert load_state(raw) == s


def test_frozen():
    s = new_state()
    with pytest.raises(ValidationError):
        s.os = "windows"  # type: ignore[misc]


@pytest.mark.parametrize("raw", [b"{", b"[]", json.dumps({"schema": "x"}).encode(),
                                 json.dumps({"schema": "selfmcp.install-state"}).encode()])
def test_bad_files_are_refused(raw):
    with pytest.raises(StateError):
        load_state(raw)


def test_newer_version_is_refused_with_a_plain_reason():
    data = json.loads(dump_state(new_state()))
    data["version"] = SCHEMA_VERSION + 1
    with pytest.raises(StateTooNew, match="newer installer"):
        load_state(data)


def test_every_older_version_has_a_migration():
    assert all(v in MIGRATIONS for v in range(1, SCHEMA_VERSION))


def test_unknown_keys_are_refused():
    data = json.loads(dump_state(new_state()))
    data["ssh_password"] = "x"
    with pytest.raises(StateError):
        load_state(data)


def test_state_refuses_a_secret_anywhere():
    s = new_state()
    key = planted_value("anthropic_key", "state")
    with pytest.raises(ValidationError, match="must not hold a secret"):
        s.with_phase("ssh", status="failed", message=f"login failed with {key}")
    with pytest.raises(ValidationError, match="must not hold a secret"):
        s.touch(clients=(ClientRewrite(client="cursor", config_path=key),))


def test_public_random_fields_are_allowed():
    s = new_state().touch(target=Target(host="203.0.113.10",
                                        host_fingerprint="SHA256:" + "Ab9" * 14 + "x"))
    assert s.target.host_fingerprint


def test_cloud_needs_a_host_local_does_not():
    with pytest.raises(ValidationError):
        Target(mode="cloud")
    assert new_state(mode="local").target.local_port == 8765


def test_client_rewrite_order_add_login_verify_remove():
    with pytest.raises(ValidationError, match="login before"):
        ClientRewrite(client="codex", config_path="c", login_done=True)
    with pytest.raises(ValidationError, match="verified before"):
        ClientRewrite(client="codex", config_path="c", self_added=True, verified=True)
    with pytest.raises(ValidationError, match="removed before"):
        ClientRewrite(client="codex", config_path="c", self_added=True, login_done=True,
                      removed=("git",))
    ok = ClientRewrite(client="codex", config_path="c", self_added=True, login_done=True,
                       verified=True, removed=("git",))
    assert ok.removed == ("git",)


def test_cleanup_trash_needs_its_gates():
    with pytest.raises(ValidationError, match="gates"):
        CleanupGroup(group="notes", items=3, choice="trash")
    assert CleanupGroup(group="notes", items=3, enabled=True, choice="trash").choice == "trash"
    assert CleanupGroup(group="notes").choice == "keep"


def test_server_copy_has_no_local_paths_and_merges_back():
    local = new_state().touch(
        clients=(ClientRewrite(client="cursor", config_path="/home/x/.cursor/mcp.json",
                               backup_dir="/home/x/.selfmcp/backups/1"),),
        scan=ScanSummary(os="macos", findings_file="scan-1.jsonl", counts={"mcp_entry": 3}))
    server = local.server_copy()
    text = json.dumps(server)
    assert "/home/x" not in text and "scan-1.jsonl" not in text
    merged = merge_server_copy(server, local)
    assert merged.clients[0].config_path == "/home/x/.cursor/mcp.json"
    assert merged.scan is not None and merged.scan.findings_file == "scan-1.jsonl"
    other = merge_server_copy(server, new_state())  # another install: paths not reused
    assert other.clients[0].config_path == ""


def test_with_phase_revalidates():
    s = new_state()
    with pytest.raises(ValidationError):
        s.with_phase("scan", status="bogus")
    with pytest.raises(ValidationError):
        s.with_phase("scan", message="two\x00lines")


def test_phases_must_be_complete():
    data = json.loads(dump_state(new_state()))
    del data["phases"]["cleanup"]
    with pytest.raises(StateError):
        load_state(data)
    assert isinstance(load_state(dump_state(new_state())), InstallState)


def test_client_rewrite_holds_several_config_paths():
    a = "C:\\Users\\u\\AppData\\Roaming\\Claude\\claude_desktop_config.json"
    b = "C:\\Users\\u\\AppData\\Local\\Packages\\Claude_x\\LocalCache\\Roaming\\Claude\\" \
        "claude_desktop_config.json"
    old = ClientRewrite(client="claude_desktop", config_path=a)  # an older record
    assert old.config_paths == (a,)
    both = ClientRewrite(client="claude_desktop", config_paths=(a, b))
    assert both.config_path == a and both.config_paths == (a, b)
    first = ClientRewrite(client="claude_desktop", config_path=b, config_paths=(a, b))
    assert first.config_paths == (b, a)
    assert ClientRewrite(client="cursor", config_path="").config_paths == ()
    local = new_state().touch(clients=(both,))
    server = local.server_copy()
    assert "AppData" not in json.dumps(server)
    merged = merge_server_copy(server, local)
    assert merged.clients[0].config_paths == (a, b)
    assert merge_server_copy(server, new_state()).clients[0].config_paths == ()
    assert load_state(dump_state(local)).clients[0].config_paths == (a, b)

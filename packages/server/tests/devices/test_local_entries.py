"""How a device runs its local MCPs, without values (ADR 0085)."""

from __future__ import annotations

import json
import os
import secrets
import stat
import uuid
from pathlib import Path
from typing import Any

import pytest

from selfmcp_server.devices.local_entries import (
    EntryRefused,
    LocalEntryStore,
    clean_entry,
    snippet,
)

pytestmark = [pytest.mark.devices]


def test_entry_shape_and_snippet_round_trip() -> None:
    e = clean_entry({"command": "npx", "args": ["-y", "@playwright/mcp", "--browser", "chrome"],
                     "env": ["DISPLAY", "DISPLAY"]})
    assert e == {"command": "npx", "args": ["-y", "@playwright/mcp", "--browser", "chrome"],
                 "env": ["DISPLAY"], "headers": []}
    body = json.loads(snippet("browser", e))["mcpServers"]["browser"]
    assert body == {"command": "npx", "args": ["-y", "@playwright/mcp", "--browser", "chrome"],
                    "env": {"DISPLAY": ""}}
    remote = clean_entry({"url": "https://mcp.example.com/mcp", "type": "http",
                          "headers": ["Authorization"]})
    body = json.loads(snippet("docs", remote))["mcpServers"]["docs"]
    assert body == {"url": "https://mcp.example.com/mcp", "type": "http",
                    "headers": {"Authorization": ""}}
    assert clean_entry({"fixed": True}) == {"fixed": True}


@pytest.mark.parametrize("bad", [
    None, [], {}, {"command": "npx", "url": "https://a.example.com/mcp"},
    {"fixed": True, "command": "npx"},
    {"command": "npx", "args": "not-a-list"},
    {"command": "npx", "env": {"NAME": "value"}},  # values are never accepted
    {"command": "npx", "env": ["bad name"]},
    {"url": "https://a.example.com/mcp?api_key=PLACEHOLDER"},
    {"command": "npx", "type": "carrier-pigeon"},
    {"command": "line\nbreak"},
])
def test_bad_entries_are_refused(bad: object) -> None:
    with pytest.raises(EntryRefused):
        clean_entry(bad)


def test_secret_shaped_values_are_refused_without_echo() -> None:
    key = "sk-" + "proj-" + secrets.token_hex(16)
    with pytest.raises(EntryRefused) as e:
        clean_entry({"command": "npx", "args": ["x", key]})
    assert key not in str(e.value)


def test_store_is_owner_only_and_checks_again_on_read(tmp_path: Path) -> None:
    store = LocalEntryStore.for_data_dir(tmp_path)
    did = uuid.uuid4()
    assert store.get(did) == {}
    ok, refused = store.put(did, {"browser": {"command": "npx", "args": ["x"]},
                                  "you-are-owner": {"command": "npx"},
                                  "blender": {"fixed": True}})
    assert (ok, refused) == (2, 1)
    if os.name == "posix":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    # a tampered file: bad rows are skipped on read
    data = json.loads(store.path.read_text())
    data[str(did)]["admin"] = {"command": "npx"}
    data[str(did)]["browser"]["env"] = {"KEY": "value"}
    store.path.write_text(json.dumps(data))
    assert store.get(did) == {"blender": {"fixed": True}}
    store.forget(did, "blender")
    assert store.get(did) == {}
    with pytest.raises(EntryRefused):
        store.put(did, {f"t{i}": {"fixed": True} for i in range(65)})


def test_instances_share_one_lock_and_temp_files_do_not_collide(tmp_path: Path) -> None:
    """The setup API and the panel each build a store: concurrent writes for two
    devices both survive."""
    import threading
    devs = [uuid.uuid4() for _ in range(8)]
    errors: list[BaseException] = []

    def write(d: Any) -> None:
        try:
            LocalEntryStore.for_data_dir(tmp_path).put(d, {"x": {"fixed": True}})
        except BaseException as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=write, args=(d,)) for d in devs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    store = LocalEntryStore.for_data_dir(tmp_path)
    assert all(store.get(d) == {"x": {"fixed": True}} for d in devs)
    assert not list((tmp_path / "devices").glob("*.tmp"))
    assert LocalEntryStore(tmp_path / "devices")._lock is store._lock


def test_moved_markers_and_drop_device(tmp_path: Path) -> None:
    store = LocalEntryStore.for_data_dir(tmp_path)
    a, b = uuid.uuid4(), uuid.uuid4()
    store.put(a, {"browser": {"command": "npx", "args": ["example-mcp"]}})
    store.put(b, {"browser": {"fixed": True}})
    store.mark_moved(a, "browser", "d_abc")
    store.mark_moved(a, "browser2", "not a draft id")  # ignored
    assert store.moved(a) == {"browser": "d_abc"} and store.moved(b) == {}
    store.put(a, {})  # the installer's empty set clears entries, not move markers
    assert store.get(a) == {} and store.moved(a) == {"browser": "d_abc"}
    store.drop_device(a)
    assert store.moved(a) == {} and store.get(b) == {"browser": {"fixed": True}}

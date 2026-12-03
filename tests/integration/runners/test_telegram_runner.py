"""WS-TG in a real runner (PLAN M2b, ADR 0038): the Telegram connector is packed with
``tools/pack_connector.py`` (ADR 0032), installed offline and started from its own manifest.

No Telegram: one run uses the connector's fake adapter, the other starts the real adapter
without a session on a network that reaches nothing. Needs Docker and, once, PyPI."""

from __future__ import annotations

import importlib.util
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from selfmcp_orchestrator.engine import BadRequest
from selfmcp_orchestrator.mapping import run_spec

from .conftest import ROOT, Bed, install_local, mcp_call, wait_socket

pytestmark = [pytest.mark.m2b, pytest.mark.runners, pytest.mark.connectors]

TG = ROOT / "connectors" / "telegram"
GROUP, CHANNEL = -1001, -1002  # group and channel ids are negative (the argv regression)
WORLD = {"chats": [{"id": 2001, "title": "Alice Example", "username": "alice_example"},
                   {"id": GROUP, "title": "Team chat", "kind": "group"},
                   {"id": CHANNEL, "title": "News channel", "kind": "channel"}],
         "messages": [{"chat_id": 2001, "text": "Lunch at noon tomorrow?"},
                      {"chat_id": GROUP, "text": "Release notes are ready", "sender_id": 2001,
                       "sender_name": "Alice Example"},
                      {"chat_id": CHANNEL, "text": "Lunch menus of the week"}]}
ENV = {"api_hash": "0123456789abcdef" * 2}  # fixture value, not a real hash


def _packer() -> Any:
    spec = importlib.util.spec_from_file_location("pack_connector",
                                                  ROOT / "tools" / "pack_connector.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def packed(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """The connector as the pack tool ships it, plus a fake world file for ``--fake-data``."""
    out = tmp_path_factory.mktemp("tg-pack")
    try:
        tgz = Path(_packer().pack(TG, out)).read_bytes()
    except SystemExit as exc:
        if "pyaes" in str(exc) or "No solution" in str(exc):
            raise  # the packing regression itself: never hide it behind a skip
        pytest.skip(f"cannot pack the connector (needs PyPI once): {str(exc)[-200:]}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(tgz), mode="r:gz") as src, \
            tarfile.open(fileobj=buf, mode="w:gz") as dst:
        names = set()
        for member in src:
            names.add(member.name.removeprefix("./"))
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
        data = json.dumps(WORLD).encode()
        info = tarfile.TarInfo("fixture-world.json")
        info.size, info.mode = len(data), 0o644
        dst.addfile(info, io.BytesIO(data))
    assert "pyaes/__init__.py" in names  # built from the hash-pinned source archive
    # Telethon ships as bytecode only (start-up memory, ADR 0038 #12)
    assert "telethon/__init__.pyc" in names and "telethon/__init__.py" not in names
    assert not any("__pycache__" in n for n in names)
    assert "selfmcp_tg/server.py" in names and "selfmcp_connector_sdk/__init__.py" in names
    return buf.getvalue()


def _manifest() -> dict[str, Any]:
    return dict(yaml.safe_load((TG / "selfmcp.connector.yaml").read_text()))


async def test_packed_connector_runs_from_its_manifest_on_the_fake(bed: Bed, orch: Any,
                                                                   packed: bytes) -> None:
    o, _ = orch
    manifest = _manifest()
    key = await install_local(o, manifest["id"], packed)
    spec = run_spec(manifest, instance="tg_fake1", artifact=key,
                    config={"api_id": 12345, "cache_chats": f"{GROUP},{CHANNEL}",
                            "cache_backfill": 500, "events_from": "private"},
                    secrets={**ENV, "session": "fxtg_runner-test-session"})
    assert f"--cache-chats={GROUP},{CHANNEL}" in spec.command  # one argv item per flag
    assert spec.mode == "service" and spec.event_types == ("message.received",)
    assert spec.output_slots == ("session", "bot_owner") and spec.limits.memory_mb == 160
    assert len(spec.network.cidrs) == 9 and spec.network.hosts == ()
    # ADR 0029 #4: CIDR egress needs the host firewall, which Local mode and this bed do not
    # have, so the unchanged manifest is refused here (ADR 0038 #11). Fail closed.
    with pytest.raises(BadRequest, match="firewall=host"):
        await o.start(spec)
    spec = spec.model_copy(update={
        "command": (*spec.command, "--adapter=fake", "--fake-data=/app/src/fixture-world.json"),
        "network": spec.network.model_copy(update={"egress": "none", "cidrs": ()})})
    st = await o.start(spec)
    await wait_socket(bed, "tg_fake1", st.app_token)
    t = st.app_token
    health = mcp_call(bed, "tg_fake1", t, "__health")
    assert health["status"] == "ok" and health["cached"] == 2, health  # both negative ids
    assert health["account"] == "@fixture_owner" and health["bot"] == "off"
    chats = mcp_call(bed, "tg_fake1", t, "chats")
    assert {c["id"] for c in chats["chats"]} == {2001, GROUP, CHANNEL}
    found = mcp_call(bed, "tg_fake1", t, "search", query="lunch")
    assert {m["chat_id"] for m in found["messages"]} == {2001, CHANNEL}
    cached = mcp_call(bed, "tg_fake1", t, "search", query="release", chat=str(GROUP))
    assert [m["text"] for m in cached["messages"]] == ["Release notes are ready"]
    stats = await o.stats("tg_fake1")
    print(f"\nMEASURE telegram_fake_mem_bytes={stats['memory_bytes']} pids={stats['pids']}")
    assert stats["memory_bytes"] < 100 * 1024 * 1024
    assert o.status("tg_fake1").state == "running"
    await o.remove("tg_fake1")


async def test_real_adapter_loads_within_the_memory_limit(bed: Bed, orch: Any,
                                                          packed: bytes) -> None:
    """Telethon, cryptography, pydantic and the MCP SDK loaded, under the manifest's limits.
    No session, so nothing is dialled; the network reaches nothing anyway."""
    o, _ = orch
    manifest = _manifest()
    key = await install_local(o, manifest["id"], packed)
    spec = run_spec(manifest, instance="tg_real1", artifact=key,
                    config={"api_id": 12345, "cache_chats": "", "cache_backfill": 500,
                            "events_from": "private"}, secrets=ENV)
    spec = spec.model_copy(update={
        "network": spec.network.model_copy(update={"egress": "none", "cidrs": ()})})
    assert "--adapter=fake" not in spec.command
    st = await o.start(spec)
    await wait_socket(bed, "tg_real1", st.app_token)
    health = mcp_call(bed, "tg_real1", st.app_token, "__health")
    assert health["status"] == "auth_required" and health["egress"] == "ok", health
    first = mcp_call(bed, "tg_real1", st.app_token, "__setup", session="st_1")
    assert first["status"] == "need_input" and first["step"]["id"] == "phone", first
    loaded = mcp_call(bed, "tg_real1", st.app_token, "__setup", session="st_1", step="phone",
                      answers={"phone": "+15550100001"})
    # the login really went into Telethon and found no route: an answer, not a crash
    assert loaded["status"] == "error" and "cannot be reached" in loaded["message"], loaded
    stats = await o.stats("tg_real1")
    print(f"\nMEASURE telegram_real_mem_bytes={stats['memory_bytes']} pids={stats['pids']} "
          f"limit_bytes={stats['limit_bytes']}")
    assert stats["limit_bytes"] == 160 * 1024 * 1024
    assert stats["memory_bytes"] < 125 * 1024 * 1024  # headroom under the 160 MB limit
    assert o.status("tg_real1").state == "running"
    await o.remove("tg_real1")

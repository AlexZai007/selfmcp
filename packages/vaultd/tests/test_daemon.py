"""Settings, process hardening and the daemon as a real process."""

import os
import signal
import stat
import subprocess
import sys
import tempfile
import time

import pytest

if sys.platform == "win32":  # vaultd hardens a Linux process (rlimits, cgroups)
    pytest.skip("vaultd runs in a Linux container only", allow_module_level=True)

from selfmcp_vaultd.hardening import cgroup_memory
from selfmcp_vaultd.settings import Settings, SettingsError, load_server_key, relying_party

from .conftest import VAULT_TABLES

pytestmark = [pytest.mark.m3, pytest.mark.vault]
ENV = {"SELFMCP_VAULTD_DATABASE_URL": "postgresql://u@db/x", "SELFMCP_VAULTD_PEERS": "app=1"}


def test_settings_defaults_and_refusals():
    s = Settings.from_env({**ENV, "SELFMCP_PUBLIC_URL": "https://hub.test:8443/"})
    assert s.socket_path == "/run/selfmcp/vault.sock" and s.socket_mode == 0o660
    assert (s.kdf.memory_kib, s.kdf.time_cost) == (256 * 1024, 3)
    assert (s.rp.rp_id, s.rp.origins) == ("hub.test", ("https://hub.test:8443",))
    assert dict(s.peers) == {1: "app"}
    for bad in ({"SELFMCP_VAULTD_PEERS": ""}, {"SELFMCP_VAULTD_DATABASE_URL": ""},
                {"SELFMCP_VAULTD_KDF_MEMORY_KIB": "1024"},  # a weak KDF is refused in prod
                {"SELFMCP_PUBLIC_URL": "ftp://x"}):
        with pytest.raises(SettingsError):
            Settings.from_env({**ENV, **bad})
    weak = Settings.from_env({**ENV, "SELFMCP_ENV": "test",
                              "SELFMCP_VAULTD_KDF_MEMORY_KIB": "64"})
    assert weak.kdf.memory_kib == 64
    assert relying_party("http://localhost:8000", "https://a.test/, ").origins == (
        "http://localhost:8000", "https://a.test")


def test_server_key_is_created_once_private_and_never_rewritten(tmp_path):
    path = tmp_path / "keys" / "server.key"
    key = load_server_key(str(path))
    assert len(key) == 32 and load_server_key(str(path)) == key
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.write_bytes(b"short")
    with pytest.raises(SettingsError):
        load_server_key(str(path))
    assert path.read_bytes() == b"short"  # a damaged key is reported, not replaced


def test_hardening_in_a_child_process():
    code = ("import json,resource;from selfmcp_vaultd.hardening import harden;"
            "r=harden();r['core']=list(resource.getrlimit(resource.RLIMIT_CORE));"
            "print(json.dumps(r))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    import json

    report = json.loads(out)
    assert report["core_limit_zero"] is True and report["core"] == [0, 0]
    assert "key_mlock" in report
    if sys.platform.startswith("linux"):
        assert report["not_dumpable"] is True


def test_cgroup_limits_are_read_as_the_kernel_states_them(tmp_path):
    (tmp_path / "memory.max").write_text("335544320\n")
    (tmp_path / "memory.swap.max").write_text("0\n")
    assert cgroup_memory(str(tmp_path)) == {"memory_max": 335544320, "swap_max": 0}
    (tmp_path / "memory.swap.max").write_text("max\n")
    assert cgroup_memory(str(tmp_path))["swap_max"] is None
    assert cgroup_memory(str(tmp_path / "none")) == {}


def test_daemon_imports_no_orm_and_no_web_stack():
    """320 MB container: the daemon must stay small (ADR 0040 #5)."""
    code = ("import sys, selfmcp_vaultd.engine, selfmcp_vaultd.server, selfmcp_vaultd.store,"
            " selfmcp_vaultd.settings, selfmcp_vaultd.hardening;"
            "bad=[m for m in ('sqlalchemy','alembic','fastapi','pydantic','asyncpg',"
            "'selfmcp_server','webauthn','argon2') if m in sys.modules];print(bad)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout.strip()
    assert out == "[]"


@pytest.mark.integration
@pytest.mark.timeout(60)
def test_daemon_process_end_to_end(migrated_db_url, password):
    """``selfmcp-vaultd`` against Postgres: starts, serves, restarts locked, stops on TERM
    and leaves no socket behind."""
    import asyncio

    import psycopg

    from selfmcp_vaultd.client import VaultdClient

    with psycopg.connect(migrated_db_url, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {VAULT_TABLES}")
    with tempfile.TemporaryDirectory(prefix="svd", dir="/tmp") as d:
        sock = os.path.join(d, "vault.sock")
        env = {**os.environ, "SELFMCP_ENV": "test", "SELFMCP_VAULTD_SOCKET": sock,
               "SELFMCP_VAULTD_DATABASE_URL": migrated_db_url,
               "SELFMCP_VAULTD_SERVER_KEY_FILE": os.path.join(d, "server.key"),
               "SELFMCP_VAULTD_PEERS": f"app={os.getuid()}",
               "SELFMCP_VAULTD_KDF_MEMORY_KIB": "64", "SELFMCP_VAULTD_KDF_TIME": "1",
               "SELFMCP_PUBLIC_URL": "https://hub.test"}

        def start() -> subprocess.Popen:
            p = subprocess.Popen([sys.executable, "-c",
                                  "import selfmcp_vaultd; selfmcp_vaultd.main([])"],
                                 env=env, stderr=subprocess.PIPE, text=True)
            for _ in range(200):  # bound at 0600 first, then opened to the group
                if p.poll() is not None or (os.path.exists(sock)
                                            and stat.S_IMODE(os.stat(sock).st_mode) == 0o660):
                    break
                time.sleep(0.05)
            assert p.poll() is None, p.stderr.read()
            return p

        def health() -> int:
            return subprocess.run([sys.executable, "-c",
                                   "import selfmcp_vaultd; selfmcp_vaultd.main(['healthcheck'])"],
                                  env=env).returncode

        async def first() -> str:
            c = VaultdClient(sock)
            await c.init(password)
            await c.declare_slots("up", ["t"], [])
            await c.set_slot("up", "t", "tok-" + password)
            item = await c.add_item("note", "personal", "n", {"a": "b"})
            await c.close()
            return item.id

        async def second(item_id: str) -> None:
            c = VaultdClient(sock)
            st = await c.status()
            assert (st.state, st.locked_reason) == ("locked", "restart")
            assert await c.resolve_slots("up", {"t": "t"}) == {"t": "tok-" + password}
            await c.unlock(password=password)
            assert [m.id for m in await c.list_meta(cls="personal")] == [item_id]
            await c.close()

        p = start()
        try:
            assert stat.S_IMODE(os.stat(sock).st_mode) == 0o660
            assert health() == 0
            item_id = asyncio.run(first())
        finally:
            p.send_signal(signal.SIGTERM)
            assert p.wait(10) == 0
        assert not os.path.exists(sock) and health() == 1
        log = p.stderr.read()
        assert "hardening" in log and password not in log
        p = start()
        try:
            asyncio.run(second(item_id))
        finally:
            p.send_signal(signal.SIGTERM)
            p.wait(10)

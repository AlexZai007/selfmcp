"""Server keys in backups (ADR 0074 #4, ADR 0078): ``wrap_server_key`` seals vaultd's key and
the app's key files under VK; a restore to a fresh host (new ``server.key``, the old
database) opens them with the password or the recovery phrase and gets the service class
back. Secret-shaped values are built at run time."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

import pytest

from selfmcp_core.contracts.approvals import b64url, b64url_decode
from selfmcp_core.contracts.secrets import VaultLocked
from selfmcp_core.contracts.vault import (
    VaultBadCredentials,
    VaultError,
    VaultForbidden,
    VaultInvalidParams,
)
from selfmcp_vaultd.settings import SettingsError, load_server_key, store_server_key
from selfmcp_vaultd.testing import make_engine, running_vaultd

from .conftest import app

pytestmark = [pytest.mark.m6, pytest.mark.vault]
UP = "u_backup"


def _app_keys() -> dict[str, str]:
    return {"server.key": b64url(os.urandom(32)), "outbox.key": b64url(os.urandom(32))}


def _seed(engine) -> tuple[str, str]:
    token = "tok-" + secrets.token_hex(8)
    app(engine, "declare_slots", upstream_id=UP, inputs=["api_token"], outputs=[])
    app(engine, "set_slot", upstream_id=UP, slot="api_token", value=token)
    personal = app(engine, "add_item", type="note", cls="personal", title="n",
                   fields={"body": "b-" + secrets.token_hex(4)})
    return token, personal["id"]


def _restored_db(store, clock, written: list[bytes]):
    """The same rows under a fresh server.key, as after pg_restore on a new host."""
    return make_engine(store=store, clock=clock, server_key=os.urandom(32),
                       key_writer=written.append)


@pytest.mark.parametrize("how", ["password", "recovery_phrase"])
def test_restore_to_a_fresh_host_gets_the_service_class_back(store, clock, server_key,
                                                             password, how):
    first = make_engine(store=store, clock=clock, server_key=server_key)
    phrase = app(first, "init", password=password)["recovery_phrase"]
    token, _ = _seed(first)
    keys = _app_keys()
    wrapped = app(first, "wrap_server_key", app_keys=keys)["wrapped"]
    assert server_key not in b64url_decode(wrapped)
    first.close()

    written: list[bytes] = []
    fresh = _restored_db(store, clock, written)
    st = app(fresh, "status")
    assert st["state"] == "locked" and st["service_ready"] is False
    with pytest.raises(VaultLocked):  # VK first: the wrap is sealed by it
        app(fresh, "unwrap_server_key", wrapped=wrapped)
    secret = password if how == "password" else phrase
    assert app(fresh, "unlock", **{how: secret})["state"] == "unlocked"
    out = app(fresh, "unwrap_server_key", wrapped=wrapped)
    assert out["app_keys"] == keys and out["service_ready"] is True
    assert written == [server_key]
    assert app(fresh, "status")["service_ready"] is True
    assert fresh.handle("orchestrator", "resolve_slots", {
        "upstream_id": UP, "refs": {"api_token": "api_token"}})["values"] == {
            "api_token": token}
    # the same key again changes nothing on disk
    app(fresh, "unwrap_server_key", wrapped=wrapped)
    assert written == [server_key]


def test_refusals(unlocked, store, clock, password):
    wrapped = app(unlocked, "wrap_server_key", app_keys=_app_keys())["wrapped"]
    with pytest.raises(VaultForbidden):
        unlocked.handle("worker", "wrap_server_key", {"app_keys": {}})
    with pytest.raises(VaultForbidden):
        unlocked.handle("orchestrator", "unwrap_server_key", {"wrapped": wrapped})
    for bad in ({"../x": b64url(b"k")}, {"k": b64url(b"")}, {"k": "not base64 !"},
                {f"k{i}": b64url(b"k") for i in range(17)}, ["k"]):
        with pytest.raises(VaultInvalidParams):
            app(unlocked, "wrap_server_key", app_keys=bad)
    with pytest.raises(VaultInvalidParams):
        app(unlocked, "unwrap_server_key", wrapped=b64url(b"something else"))
    # a wrap from another vault (another VK) does not open
    other = make_engine(clock=clock)
    app(other, "init", password=password)
    foreign = app(other, "wrap_server_key", app_keys={})["wrapped"]
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "unwrap_server_key", wrapped=foreign)
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultLocked):
        app(unlocked, "wrap_server_key", app_keys={})


def test_a_key_that_does_not_open_this_vault_is_refused(store, clock, password):
    """Same VK, other server key (a wrap made before the service class was re-keyed is
    impossible today; a crafted one must still not replace the key)."""
    import json

    from selfmcp_vaultd import crypto

    written: list[bytes] = []
    eng = make_engine(store=store, clock=clock, key_writer=written.append)
    app(eng, "init", password=password)
    body = json.dumps({"v": 1, "vaultd": b64url(os.urandom(32)), "app": {}}).encode()
    assert eng._vk is not None
    forged = b"skw1" + crypto.seal(eng._vk.raw(), body, b"server_key_backup|v1")
    with pytest.raises(VaultError):
        app(eng, "unwrap_server_key", wrapped=b64url(forged))
    assert written == [] and app(eng, "status")["service_ready"] is True


def test_store_server_key_keeps_the_old_file(tmp_path):
    path = str(tmp_path / "server.key")
    old = load_server_key(path)
    new = os.urandom(32)
    aside = store_server_key(path, new)
    assert aside is not None and Path(aside).read_bytes() == old
    assert load_server_key(path) == new
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with pytest.raises(SettingsError):
        store_server_key(path, b"short")


async def test_through_the_socket(password):
    async with running_vaultd() as (c, _eng):
        await c.init(password)
        keys = {"server.key": os.urandom(32)}
        wrapped = await c.wrap_server_key(keys)
        assert await c.unwrap_server_key(wrapped) == keys

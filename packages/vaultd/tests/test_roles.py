"""Peer roles (ARCH §6.4): the role comes from the kernel, the table from RPC_METHODS."""

import os

import pytest

from selfmcp_core.contracts.approvals import ApprovalTarget
from selfmcp_core.contracts.vault import (
    ROLES,
    RPC_METHODS,
    WORKER_DENIED,
    VaultForbidden,
    VaultInvalidParams,
    VaultUnavailable,
)
from selfmcp_vaultd.server import peer_uid, role_by_uid
from selfmcp_vaultd.settings import SettingsError, parse_peers
from selfmcp_vaultd.testing import running_vaultd

from .conftest import app

pytestmark = [pytest.mark.m3, pytest.mark.vault]


@pytest.mark.parametrize("role", ROLES)
def test_role_table_is_enforced_before_anything_else(engine, role):
    """Every method x role: a forbidden call fails as forbidden_role even with garbage
    parameters and an uninitialized vault; an allowed one gets past the role check."""
    for name, m in RPC_METHODS.items():
        try:
            engine.handle(role, name, {"definitely": "not a parameter"})
        except VaultForbidden:
            assert not m.allows(role), name
        except VaultInvalidParams:
            assert m.allows(role), name
        else:
            pytest.fail(f"{name} accepted unknown parameters")


def test_worker_cannot_reveal_or_write(unlocked, passkey):
    item = app(unlocked, "add_item", type="login", cls="personal", title="Bank",
               fields={"password": "p-" + os.urandom(6).hex()})
    token = passkey.approve("vault.reveal", ApprovalTarget(item["id"], "password"),
                            clock=unlocked.clock)
    for role in ("worker", "orchestrator"):
        with pytest.raises(VaultForbidden):  # even with a perfectly valid approval
            unlocked.handle(role, "decrypt_for_reveal", {
                "item": item["id"], "field": "password", "approval": token.to_wire()})
    assert {"decrypt_for_reveal", "totp_code", "add_item", "update_item", "trash_item",
            "unlock", "lock", "passkey_pin", "bind_slot", "set_slot", "write_output",
            "blob_get", "approval_verify"} <= WORKER_DENIED
    assert not unlocked.audit_log  # nothing was decrypted
    # the approval was not burned by the refused calls
    assert app(unlocked, "decrypt_for_reveal", item=item["id"], field="password",
               approval=token.to_wire())["value"]


def test_unknown_method_and_bad_params(engine):
    with pytest.raises(VaultInvalidParams):
        engine.handle("app", "drop_everything", {})
    with pytest.raises(VaultInvalidParams):
        engine.handle("app", "lock", {})  # missing required
    with pytest.raises(VaultInvalidParams):
        engine.handle("app", "status", ["not", "an", "object"])  # type: ignore[arg-type]


def test_peer_map_refuses_one_uid_for_two_roles():
    assert parse_peers("app=10001, worker=10002,orchestrator=0") == {
        10001: "app", 10002: "worker", 0: "orchestrator"}
    for bad in ("app=10001,worker=10001", "root=0", "app=abc", "app"):
        with pytest.raises(SettingsError):
            parse_peers(bad)


async def test_role_is_taken_from_the_socket_peer_uid(passkey, unlocked):
    """Real socket, real kernel credentials: this process's uid is mapped to ``worker``, so
    whatever it sends it is a worker; with no mapping it is disconnected."""
    me = os.getuid()
    item = app(unlocked, "add_item", type="login", cls="personal", title="Bank",
               fields={"password": "p-" + os.urandom(6).hex()})
    async with running_vaultd(unlocked, peer_role=role_by_uid({me: "worker"})) as (c, _):
        writer = (await c._connect())[1]
        assert peer_uid(writer.get_extra_info("socket")) == me
        assert (await c.status()).state == "unlocked"
        token = passkey.approve("vault.reveal", ApprovalTarget(item["id"], "password"),
                                clock=unlocked.clock)
        with pytest.raises(VaultForbidden):
            await c.decrypt_for_reveal(item["id"], "password", token)
        with pytest.raises(VaultForbidden):  # a role named in the message changes nothing
            await c.call("lock", reason="manual")
    async with running_vaultd(unlocked, peer_role=role_by_uid({me + 1: "app"})) as (c, _):
        with pytest.raises(VaultUnavailable):
            await c.status()


async def test_health_probe_uid_gets_status_and_nothing_else(unlocked):
    me = os.getuid()
    async with running_vaultd(unlocked, peer_role=role_by_uid({}, health_uid=me)) as (c, _):
        assert (await c.status()).state == "unlocked"
        for call in (c.list_meta(), c.touch(), c.resolve_slots("up", {}), c.lock()):
            with pytest.raises(VaultForbidden):
                await call
    # a uid that is mapped keeps its mapped role even if it is also the daemon's own
    async with running_vaultd(unlocked, peer_role=role_by_uid({me: "worker"},
                                                               health_uid=me)) as (c, _):
        assert await c.list_meta() == []

"""ADR 0096: owner-configurable approvals. The store, presets and "lowers"; the vault
tools under full access and under "ask"; guests never."""

from __future__ import annotations

import os
import uuid

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.scrub import Scrubber
from selfmcp_core.testing.fakes import call_context, guest, principal
from selfmcp_core.testing.m3_fakes import FakeApprovals, FakeAuthenticator, FakeVault
from selfmcp_server.modules.approvals.subjects import RequestSubject
from selfmcp_server.modules.permissions import KEYS, Permissions, Policy, allows, lowers
from selfmcp_server.modules.vault import VaultProvider, VaultService
from selfmcp_server.modules.vault.service import VaultDelete, VaultEdit

URL = "https://hub.test"


def test_presets_overrides_and_lowers(tmp_path) -> None:
    store = Permissions.for_data_dir(tmp_path)
    owner = principal()
    assert store.get().preset == "full" and all(store.allowed(owner, k) for k in KEYS)
    strict = Policy("strict", {"mcp.restart": "allow"}, {"u_x": {"send": "allow"}})
    store.set(strict)
    assert (tmp_path / "panel" / "permissions.json").stat().st_mode & 0o777 == 0o600
    got = store.get()
    assert got == strict and got.choice("mcp.restart") == "allow"
    assert not store.allowed(owner, "vault.reveal")
    assert store.effect_allowed(owner, "send", "u_x")
    assert not store.effect_allowed(owner, "send", "u_y")
    assert lowers(Policy("full"), strict) == []
    assert "vault.reveal" in lowers(strict, Policy("full"))
    assert lowers(Policy("strict"), strict) == ["mcp.restart", "mcp:u_x:send"]
    (tmp_path / "panel" / "permissions.json").write_text("{broken")
    assert store.get().preset == "full"  # a broken file falls back to the default


def test_guests_never_whatever_the_setting() -> None:
    store = Permissions(None)  # full access
    g = guest(scopes=frozenset({"mcp"}))
    assert not any(store.allowed(g, k) for k in KEYS)
    assert not store.effect_allowed(g, "send", "u_x")
    assert not allows(None, None, "vault.reveal")
    assert allows(None, principal(), "vault.add")  # balanced rules without a store
    assert not allows(None, principal(), "vault.write")


@pytest.fixture
def env():
    clock = FrozenClock()
    auth = FakeAuthenticator()
    fake = FakeVault.unlocked(clock=clock)
    fake.state.passkeys[auth.credential_id] = (auth.public_key, auth.label)
    svc = VaultService(fake, clock=clock, public_url=URL, scrubber=Scrubber())
    perms = Permissions(None)
    svc.permissions = lambda: perms
    reqs = RequestSubject(clock)
    reqs.handle("vault.edit", VaultEdit(lambda: svc))
    reqs.handle("vault.delete", VaultDelete(lambda: svc))
    svc.owner_requests = lambda: reqs
    approvals = FakeApprovals(clock=clock, passkeys=[auth])
    return fake, svc, VaultProvider(svc), perms, reqs, approvals, auth


async def test_full_access_reveals_and_changes_at_once(env) -> None:
    fake, _svc, prov, _perms, *_ = env
    fake.state.reveal_open = True
    secret = "s3-" + os.urandom(6).hex()
    item = (await fake.add_item("login", "personal", "Bank", {"password": secret})).id
    ctx = call_context(principal(connection_id=uuid.uuid4()))
    r = await prov.call("vault_reveal", {"item": item, "field": "password"}, ctx)
    assert not r.is_error and r.structured["status"] == "revealed"
    r = await prov.call("vault_update", {"item": item, "fields": {"user": "me"},
                                         "title": "Bank 2"}, ctx)
    assert r.structured["status"] == "done"
    assert set(fake.state.items[item].fields) == {"password", "user"}  # merged
    r = await prov.call("vault_delete", {"item": item}, ctx)
    assert r.structured["status"] == "trashed"
    assert [m.id for m in await fake.list_meta(trashed=True)] == [item]
    await fake.lock()
    r = await prov.call("vault_reveal", {"item": item, "field": "password"}, ctx)
    assert r.is_error  # a floor: never while locked (here: trashed and locked)


async def test_vaultd_closed_falls_back_to_the_link(env) -> None:
    fake, _svc, prov, *_ = env
    item = (await fake.add_item("login", "personal", "Bank", {"password": "x" * 9})).id
    ctx = call_context(principal(connection_id=uuid.uuid4()))
    r = await prov.call("vault_reveal", {"item": item, "field": "password"}, ctx)
    assert r.structured["status"] == "pending_approval"


async def test_ask_files_an_owner_request(env) -> None:
    fake, _svc, prov, perms, reqs, approvals, auth = env
    perms.set(Policy("strict"))
    secret = "s3-" + os.urandom(6).hex()
    item = (await fake.add_item("login", "personal", "Bank", {"password": "old-1"})).id
    ctx = call_context(principal(connection_id=uuid.uuid4()))
    r = await prov.call("vault_update", {"item": item, "fields": {"password": secret}}, ctx)
    assert r.structured["status"] == "pending_approval"
    assert r.structured["approve_url"].startswith(URL + "/i/a_")
    assert fake.state.items[item].fields["password"] == "old-1"  # nothing yet
    rid = r.structured["request_id"]
    assert secret not in repr(reqs.rows[rid])
    pending = await reqs.load(rid)
    assert secret not in repr(pending.summary)
    ch = await approvals.challenge(pending.action, pending.target)
    token = await approvals.verify(ch.id, auth.sign(ch))
    out = await reqs.decide(pending, token, approve=True, approvals=approvals)
    assert out.ok and fake.state.items[item].fields["password"] == secret
    r = await prov.call("vault_delete", {"item": item}, ctx)
    assert r.structured["status"] == "pending_approval"
    r = await prov.call("vault_add", {"title": "T", "type": "token",
                                      "fields": {"value": secret}}, ctx)
    assert r.structured["status"] == "pending_approval"

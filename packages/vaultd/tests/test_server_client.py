"""The wire (docs/schemas/vaultd-rpc.md) and the typed client, over a real Unix socket."""

import asyncio
import json
import os

import pytest

from selfmcp_core.contracts.approvals import ApprovalRejected, ApprovalTarget
from selfmcp_core.contracts.secrets import SecretNotAllowed, VaultLocked
from selfmcp_core.contracts.vault import (
    MAX_MESSAGE_BYTES,
    RPC_METHODS,
    VaultBadCredentials,
    VaultClient,
    VaultUnavailable,
)
from selfmcp_core.scrub import Scrubber
from selfmcp_core.vault_secrets import VaultSecrets
from selfmcp_vaultd.client import VaultdClient
from selfmcp_vaultd.testing import SoftPasskey, make_engine, nonces, running_vaultd

pytestmark = [pytest.mark.m3, pytest.mark.vault]


async def raw(path: str, line: bytes) -> dict:
    reader, writer = await asyncio.open_unix_connection(path, limit=MAX_MESSAGE_BYTES * 2)
    writer.write(line + b"\n")
    await writer.drain()
    out = json.loads(await reader.readline())
    writer.close()
    return out


def test_client_covers_the_contract():
    client: VaultClient = VaultdClient("/nonexistent")  # mypy checks the protocol too
    assert client.role == "app"
    for name in RPC_METHODS:
        assert callable(getattr(VaultdClient, name)), name


async def test_full_owner_flow_through_the_socket(password):
    secret = "pw-" + os.urandom(8).hex()
    async with running_vaultd() as (c, _eng):
        assert (await c.status()).state == "uninitialized"
        phrase = await c.init(password)
        st = await c.status()
        assert st.state == "unlocked" and st.relock_at is not None and not st.locked
        pk = SoftPasskey(issuer=nonces(_eng))
        assert await c.passkey_pin(pk.credential_id, pk.public_key, 0, "Phone",
                                   password=password) == 1
        with pytest.raises(VaultBadCredentials):  # the bytes alone enrol nothing
            await c.prf_enroll(pk.credential_id, pk.prf())
        nonce, until = await c.approval_challenge("passkey.prf",
                                                  ApprovalTarget(pk.credential_id))
        assert len(nonce) == 32 and until > _eng.clock.now()
        await c.prf_enroll(pk.credential_id, pk.prf(), approval=pk.approve(
            "passkey.prf", pk.credential_id, nonce=nonce))
        assert [(p.label, p.prf) for p in await c.passkey_list()] == [("Phone", True)]
        item = await c.add_item("login", "personal", "Bank", {"password": secret},
                                tags=["money"])
        assert item.fields == ("password",) and item.created_at is not None
        assert (await c.update_item(item.id, 1, title="Bank 2")).version == 2
        token = pk.approve("vault.reveal", ApprovalTarget(item.id, "password"))
        assert await c.decrypt_for_reveal(item.id, "password", token) == secret
        await c.set_policy(relock_after_s=7200)
        assert await c.change_password(password, password + "2") == {
            "prf_passkeys": 1, "recovery": True}
        password2 = password + "2"
        assert (await c.lock("lost_device")).locked_reason == "lost_device"
        with pytest.raises(VaultBadCredentials):
            await c.unlock(password=password)
        with pytest.raises(VaultLocked):
            await c.add_item("note", "personal", "n", {"a": "b"})
        assert (await c.unlock(prf=pk.prf(), credential_id=pk.credential_id)).state == "unlocked"
        await c.lock()
        assert (await c.unlock(recovery_phrase=phrase)).state == "unlocked"
        assert (await c.touch()).last_activity is not None
        sealed = await c.seal("outbox", b"d_1", b"\x00\xffbinary")
        assert await c.unseal("outbox", b"d_1", sealed) == b"\x00\xffbinary"
        await c.trash_item(item.id)
        assert await c.list_meta() == []
        with pytest.raises(VaultBadCredentials):
            await c.passkey_unpin(pk.credential_id)
        assert await c.passkey_unpin(pk.credential_id, password=password2) == 0


async def test_errors_cross_the_wire_as_codes_never_text(password):
    secret = "pw-" + os.urandom(8).hex()
    async with running_vaultd() as (c, _eng):
        await c.init(password)
        item = await c.add_item("login", "personal", "Bank", {"password": secret})
        r = await raw(c._path, json.dumps({
            "jsonrpc": "2.0", "id": 7, "method": "decrypt_for_reveal", "v": 1,
            "params": {"item": item.id, "field": "password",
                       "approval": {"note": secret}}}).encode())
        assert r == {"jsonrpc": "2.0", "id": 7, "error": {
            "code": -32010, "message": "approval_rejected",
            "data": {"code": "approval_rejected"}}}
        with pytest.raises(ApprovalRejected) as e:
            await c.call("decrypt_for_reveal", item=item.id, field="password", approval={})
        assert secret not in str(e.value)
        for line, code in ((b"not json", "invalid_params"), (b"[1,2]", "invalid_params"),
                           (b'{"jsonrpc":"2.0","id":1,"method":"status","v":99}',
                            "invalid_params"),
                           (b'{"jsonrpc":"2.0","id":1,"method":"nope"}', "invalid_params"),
                           (b'{"jsonrpc":"2.0","method":"status"}', "invalid_params")):
            assert (await raw(c._path, line))["error"]["data"]["code"] == code
        big = await raw(c._path, b'{"jsonrpc":"2.0","id":1,"method":"status","pad":"'
                        + b"x" * (MAX_MESSAGE_BYTES + 10) + b'"}')
        assert big["error"]["data"]["code"] == "invalid_params"
        assert (await c.status()).state == "unlocked"  # the daemon is fine


async def test_storage_failure_reads_as_vault_error_not_a_crash(password):
    eng = make_engine()
    async with running_vaultd(eng) as (c, _):
        await c.init(password)
        eng.store.available = False
        with pytest.raises(Exception) as e:
            await c.list_meta()
        assert getattr(e.value, "code", "") == "vault_error"
        eng.store.available = True
        assert await c.list_meta() == []


async def test_client_reports_a_dead_or_missing_daemon_and_reconnects(tmp_path, password):
    with pytest.raises(VaultUnavailable):
        await VaultdClient(str(tmp_path / "none.sock")).status()
    eng = make_engine()
    async with running_vaultd(eng) as (c, _):
        await c.init(password)
        path = c._path
    with pytest.raises(VaultUnavailable):
        await c.status()
    async with running_vaultd(eng) as (c2, _):
        assert (await c2.status()).state == "unlocked"
        assert path != c2._path


async def test_blob_streaming_helpers(password):
    async with running_vaultd() as (c, eng):
        await c.init(password)
        pk = SoftPasskey(issuer=nonces(eng))
        await c.passkey_pin(pk.credential_id, pk.public_key, 0, "k", password=password)
        doc = await c.add_item("document", "personal", "Scan", {"kind": "passport"})
        data = os.urandom(2 * 1024 * 1024 + 123)

        async def parts():
            for i in range(0, len(data), 300_000):
                yield data[i:i + 300_000]

        for source in (data, parts()):
            blob = await c.blob_put(doc.id, source)
            assert blob in await c.blob_ids(doc.id)
            token = pk.approve("vault.reveal", ApprovalTarget(doc.id, blob))
            assert await c.blob_get(doc.id, blob, token) == data
        assert (await c.list_meta())[0].blobs == 2
        small = await c.blob_put(doc.id, b"tiny")
        assert await c.blob_get(doc.id, small, pk.approve(
            "vault.reveal", ApprovalTarget(doc.id, small))) == b"tiny"


async def test_vault_secrets_adapter_over_the_real_daemon(password):
    """``SecretResolver`` + ``SecretSink`` (what the gateway uses) against real vaultd."""
    token = "tok-" + os.urandom(8).hex()
    async with running_vaultd() as (c, _eng):
        scrubber = Scrubber()
        secrets_ = VaultSecrets(c, scrubber=scrubber)
        assert secrets_.locked is True
        await c.init(password)
        assert (await secrets_.refresh()).state == "unlocked" and secrets_.locked is False
        await c.declare_slots("up_mail", ["password"], ["session"])
        await c.set_slot("up_mail", "password", token)
        assert await secrets_.resolve("password", upstream_id="up_mail",
                                      slot="password") == token
        assert token not in scrubber.scrub(f"log line with {token}")
        assert await secrets_.write_output("up_mail", "session", token + "s") == "session"
        await c.lock()
        await secrets_.touch()
        assert secrets_.locked is True
        assert await secrets_.resolve_many({"password": "password", "session": "session"},
                                           upstream_id="up_mail") == {
            "password": token, "session": token + "s"}
        with pytest.raises(SecretNotAllowed):
            await secrets_.resolve("other", upstream_id="up_mail", slot="other")
        assert await secrets_.unbind("up_mail") == 2
    assert await secrets_.refresh() is None and secrets_.locked is True
    with pytest.raises(VaultLocked):  # daemon gone reads as locked for a call
        await secrets_.resolve("password", upstream_id="up_mail", slot="password")

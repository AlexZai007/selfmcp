"""Connector secrets in vaultd (ADR 0049): the M2a store's surface over the real daemon."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound
from selfmcp_server.connectors.secrets import FileSecretStore, InstanceScrubber
from selfmcp_server.connectors.vault_store import (
    MIGRATED_SUFFIX,
    VaultdSecretStore,
    migrate_file_store,
)

pytestmark = [pytest.mark.m3, pytest.mark.vault]
SLOTS = {"u_mail": (frozenset({"password", "extra"}), frozenset({"session"}))}


def moved_aside(path: Path) -> bool:
    return not path.exists() and Path(str(path) + MIGRATED_SUFFIX).exists()


async def slots(upstream_id: str) -> tuple[frozenset[str], frozenset[str]]:
    return SLOTS.get(upstream_id, (frozenset(), frozenset()))


class PlainCipher:
    def encrypt(self, data: bytes, aad: bytes) -> bytes:
        return data

    def decrypt(self, data: bytes, aad: bytes) -> bytes:
        return data


def value(tag: str) -> str:
    return "-".join(["slot", "value", tag])  # built at run time, never a literal secret


async def test_slots_live_in_vaultd_and_work_while_locked() -> None:
    from selfmcp_vaultd.testing import running_vaultd

    async with running_vaultd() as (client, _eng):
        scrub = InstanceScrubber()
        store = VaultdSecretStore(client, slots=slots, scrubber=scrub)
        assert (await client.status()).state == "uninitialized"  # no master password yet
        assert await store.bindings("u_mail") == {}
        await store.bind_input("u_mail", "password", value("a"))
        await store.write_output("u_mail", "session", value("b"))
        assert await store.resolve("u_mail", "password") == value("a")
        assert await store.resolve("u_mail", "session") == value("b")
        assert set(await store.bindings("u_mail")) == {"password", "session"}
        assert value("a") not in scrub.scrub("u_mail", f"x {value('a')} y")
        # rules: an output is never typed in, an input never written by the connector
        with pytest.raises(SecretNotAllowed):
            await store.bind_input("u_mail", "session", "x")
        with pytest.raises(SecretNotAllowed):
            await store.write_output("u_mail", "password", "x")
        with pytest.raises(SecretNotAllowed):
            await store.bind_input("u_other", "password", "x")
        with pytest.raises(SecretNotFound):
            await store.resolve("u_mail", "extra")
        # a value pasted on the review screen, bound at install
        ref = await store.add_owner_item(value("c"))
        await store.bind_existing("u_mail", "extra", ref)
        assert await store.resolve("u_mail", "extra") == value("c")
        with pytest.raises(SecretNotAllowed):
            await store.bind_existing("u_mail", "session", ref)
        # a rotated output replaces the value in its own item
        await store.write_output("u_mail", "session", value("d"))
        assert await store.resolve("u_mail", "session") == value("d")
        assert await store.unbind("u_mail") == 3
        assert await store.bindings("u_mail") == {}


async def test_m2a_file_store_moves_into_vaultd_once(tmp_path: Path) -> None:
    from selfmcp_vaultd.testing import running_vaultd

    scrub = InstanceScrubber()
    path = tmp_path / "secrets.bin"
    cipher: Any = PlainCipher()
    old = FileSecretStore(path, cipher, slots=slots, scrubber=scrub)
    await old.bind_input("u_mail", "password", value("a"))
    await old.write_output("u_mail", "session", value("b"))
    await old.add_owner_item(value("unbound"))
    async with running_vaultd() as (client, _eng):
        new = VaultdSecretStore(client, slots=slots, scrubber=scrub)
        assert await migrate_file_store(old, new) == 2
        assert await new.resolve("u_mail", "password") == value("a")
        assert await new.resolve("u_mail", "session") == value("b")
        assert moved_aside(path)
        assert await migrate_file_store(old, new) == 0  # nothing left to move

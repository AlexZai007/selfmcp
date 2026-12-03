"""Fixtures for vaultd tests. Passwords and other secret-shaped values are built at run
time; the KDF runs at toy cost except where a test says otherwise."""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_vaultd.engine import Engine
from selfmcp_vaultd.store import MemoryStore, PgStore
from selfmcp_vaultd.testing import SoftPasskey, make_engine, nonces, totp_token

VAULT_TABLES = "vault_slot, vault_blob, vault_item, vault_meta"


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))


@pytest.fixture
def password() -> str:
    return "pw-" + secrets.token_urlsafe(12)


@pytest.fixture
def server_key() -> bytes:
    return os.urandom(32)


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        yield MemoryStore()
        return
    import psycopg

    url = request.getfixturevalue("migrated_db_url")  # skips without a test database
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {VAULT_TABLES}")
    s = PgStore(url)
    yield s
    s.close()


@pytest.fixture
def engine(store, clock, server_key) -> Engine:
    return make_engine(store=store, clock=clock, server_key=server_key)


@pytest.fixture
def unlocked(engine, password) -> Engine:
    engine.handle("app", "init", {"password": password})
    return engine


@pytest.fixture
def passkey(unlocked, password) -> SoftPasskey:
    pk = soft(unlocked)
    pin(unlocked, pk, password=password)
    return pk


def soft(engine: Engine, **kw) -> SoftPasskey:
    """A software passkey whose approvals carry nonces this engine issued."""
    return SoftPasskey(issuer=nonces(engine), **kw)


def set_totp(engine: Engine, seed: str, **how) -> None:
    """Pin the approval TOTP secret the way the panel does: a current code of the new
    secret plus the owner's proof (``password=`` or ``approval=``)."""
    import pyotp

    engine.handle("app", "totp_set", {"secret": seed, "code": pyotp.TOTP(seed).at(
        engine.clock.now()), **how})


def totp(engine: Engine, code: str, action: str, target, **kw):
    """A TOTP approval over a nonce this engine issued."""
    from selfmcp_core.contracts.approvals import ApprovalTarget

    t = ApprovalTarget.of(target)
    return totp_token(code, action, t, clock=engine.clock,  # type: ignore[arg-type]
                      nonce=nonces(engine)(action, t), **kw)


def pin(engine: Engine, pk: SoftPasskey, **how) -> dict:
    from selfmcp_core.contracts.approvals import b64url

    return engine.handle("app", "passkey_pin", {
        "credential_id": pk.credential_id, "public_key": b64url(pk.public_key),
        "sign_count": pk.sign_count, "label": pk.label, **how})


def app(engine: Engine, method: str, **params):
    return engine.handle("app", method, params)

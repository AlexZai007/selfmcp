"""ADR 0095: the Security screen registers passkeys (first one with the vault password,
pinned in vaultd), renames and removes them, and copies the sign-in authenticator secret
into vaultd so vault actions accept a typed code."""

from __future__ import annotations

import html
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.testing.m3_fakes import fake_totp
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.auth.passkeys import MemoryPasskeyStore, Passkeys

from .conftest import ORIGIN, OWNER_ID, TOTP_SEED, Env, flash_of

PAGE = "/panel/advanced/security"
VAULT_PASSWORD = "correct horse"  # FakeVault.unlocked's default
SEED = "security" + "seed"


def _soft() -> Any:
    name = "selfmcp_approvals_test_conftest"
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).parents[1] / "approvals" / "conftest.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look the module up while it loads
    spec.loader.exec_module(mod)
    return mod.SoftPasskey


SoftPasskey = _soft()


@pytest.fixture
async def sec(owner: Env, tmp_path: Path) -> Env:
    owner.deps.passkeys = Passkeys(MemoryPasskeyStore(), ServerKey(tmp_path / "pk.key"),
                                   public_url=ORIGIN, clock=owner.clock,
                                   vault=lambda: owner.vault)

    async def secret() -> str:
        return SEED

    owner.deps.owner_totp = secret
    return owner


async def _create(env: Env, key: Any, **form: str) -> Any:
    page = (await env.get(PAGE)).text
    opts = json.loads(html.unescape(re.search(r'data-options="([^"]*)"', page)[1]))  # type: ignore[index]
    state = re.search(r'name="state" value="([^"]*)"', page)[1]  # type: ignore[index]
    assert opts["authenticatorSelection"]["userVerification"] == "required"
    return await env.post(PAGE + "/passkeys", {"state": state,
                                               "credential": json.dumps(key.create(opts)),
                                               **form})


async def test_first_passkey_needs_the_vault_password(sec: Env) -> None:
    text = (await sec.get(PAGE)).text
    assert "No passkey yet." in text and "The first passkey needs your vault password" in text
    key = SoftPasskey(origin=ORIGIN, rp_id="hub.example.test")
    assert flash_of(await _create(sec, key, label="MacBook")) == "passkey_needs_password"
    assert flash_of(await _create(sec, key, label="MacBook", password="wrong")) \
        == "vault_wrong"
    assert sec.vault.state.passkeys == {}
    assert flash_of(await _create(sec, key, label="MacBook Touch ID",
                                  password=VAULT_PASSWORD)) == "passkey_added"
    assert key.id in sec.vault.state.passkeys  # pinned in vaultd
    rows = await sec.deps.passkeys.list(OWNER_ID)
    assert [r.label for r in rows] == ["MacBook Touch ID"]
    text = (await sec.get(PAGE)).text
    assert "MacBook Touch ID" in text and "approve with a passkey you already have" in text

    # rename, then remove with the vault password
    r = await sec.post(f"{PAGE}/passkeys/{key.id}/rename", {"label": "Laptop"})
    assert flash_of(r) == "passkey_renamed"
    assert (await sec.deps.passkeys.list(OWNER_ID))[0].label == "Laptop"
    r = await sec.post(f"{PAGE}/passkeys/{key.id}/revoke", {"password": VAULT_PASSWORD})
    assert flash_of(r) == "passkey_removed"
    assert await sec.deps.passkeys.list(OWNER_ID) == [] and sec.vault.state.passkeys == {}


async def test_a_later_passkey_without_password_goes_through_an_approval(sec: Env) -> None:
    first = SoftPasskey(origin=ORIGIN, rp_id="hub.example.test")
    await _create(sec, first, password=VAULT_PASSWORD)
    second = SoftPasskey(origin=ORIGIN, rp_id="hub.example.test")
    r = await _create(sec, second, label="Phone")
    assert r.headers["location"].startswith("/panel/confirm/")
    assert second.id not in sec.vault.state.passkeys  # nothing pinned before the approval
    # vaultd verifies the approval against its own factors: a code it holds (fakes: the
    # same seed the fake approvals service checks)
    sec.vault.state.totp_secret = TOTP_SEED
    done = await sec.approve(r, totp=True)
    assert done.status_code == 303 and flash_of(done) == "passkey_added"
    assert second.id in sec.vault.state.passkeys
    assert len(await sec.deps.passkeys.list(OWNER_ID)) == 2


async def test_bad_registration_and_foreign_ids_change_nothing(sec: Env) -> None:
    r = await sec.post(PAGE + "/passkeys", {"state": "x", "credential": "{}",
                                            "password": VAULT_PASSWORD})
    assert flash_of(r) == "passkey_failed"
    r = await sec.post(f"{PAGE}/passkeys/AAAA/revoke", {"password": VAULT_PASSWORD})
    assert flash_of(r) == "passkey_failed"
    key = SoftPasskey(origin="https://evil.example.test", rp_id="hub.example.test")
    assert flash_of(await _create(sec, key, password=VAULT_PASSWORD)) == "passkey_failed"
    assert sec.vault.state.passkeys == {}


async def test_codes_for_vault_actions(sec: Env) -> None:
    text = (await sec.get(PAGE)).text
    assert "Off: vault actions need a passkey." in text
    now = sec.clock.now()
    r = await sec.post(PAGE + "/vault-totp", {"password": "wrong",
                                              "code": fake_totp(SEED, now)})
    assert flash_of(r) == "vault_wrong"
    r = await sec.post(PAGE + "/vault-totp", {"password": VAULT_PASSWORD, "code": "000000"})
    assert flash_of(r) == "totp_wrong_code"
    assert sec.vault.state.totp_secret is None
    r = await sec.post(PAGE + "/vault-totp", {"password": VAULT_PASSWORD,
                                              "code": fake_totp(SEED, now)})
    assert flash_of(r) == "totp_on"
    assert sec.vault.state.totp_secret == SEED
    assert (await sec.vault.status()).totp is True
    assert "On: vault actions accept a code" in (await sec.get(PAGE)).text


async def test_codes_for_vault_actions_on_a_locked_vault(sec: Env) -> None:
    """Live finding (ADR 0095): the vault was locked and the page answered 500. The vault
    password the owner types unlocks it first."""
    await sec.vault.lock()
    r = await sec.post(PAGE + "/vault-totp", {"password": VAULT_PASSWORD,
                                              "code": fake_totp(SEED, sec.clock.now())})
    assert flash_of(r) == "totp_on"
    assert (await sec.vault.status()).totp is True


async def test_panel_allows_creating_passkeys(sec: Env) -> None:
    r = await sec.get(PAGE)
    assert "publickey-credentials-create=(self)" in r.headers["permissions-policy"]

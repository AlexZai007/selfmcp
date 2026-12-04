"""A fake vault whose recovery phrase has 24 words, like vaultd's (BIP-39, 256 bits)."""

from __future__ import annotations

import secrets

import pytest

from selfmcp_core.testing.m3_fakes import FakeVault


class Vault24(FakeVault):
    async def init(self, password: str) -> str:
        await super().init(password)
        self.state.recovery = " ".join(f"w{secrets.token_hex(2)}" for _ in range(24))
        return self.state.recovery


@pytest.fixture
def vault24() -> Vault24:
    return Vault24()

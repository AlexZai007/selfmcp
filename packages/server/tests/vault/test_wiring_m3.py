"""The shipped module list with a vault in it (ADR 0049): one client in the ``vault`` slot,
reveals on the approve page, connector secrets in vaultd."""

from __future__ import annotations

from pathlib import Path

import pytest

from selfmcp_core.settings import Settings

pytestmark = [pytest.mark.m3, pytest.mark.vault]


def test_default_modules_share_one_vault_client(tmp_path: Path) -> None:
    from selfmcp_server import connectors
    from selfmcp_server.app import DEFAULT_MODULES, build_context
    from selfmcp_server.connectors.vault_store import VaultdSecretStore
    from selfmcp_server.modules import approvals, vault

    settings = Settings(env="test", use_fakes=True, log_json=False,
                        data_dir=tmp_path / "data", public_url="http://localhost")
    ctx = build_context(settings)
    assert DEFAULT_MODULES.index("selfmcp_server.modules.vault") \
        < DEFAULT_MODULES.index("selfmcp_server.connectors")
    module = vault.get(ctx)
    assert module is not None and ctx.services.vault is module.client
    ap = approvals.get_module(ctx)
    assert ctx.services.approvals is ap.service and module.subject in ap.subjects.subjects
    assert ap.service._vault() is module.client and ap.passkeys._vault() is module.client
    secrets = connectors.get_module(ctx).secrets
    assert isinstance(secrets, VaultdSecretStore) and secrets.client is module.client


def test_without_a_vault_the_m2a_file_store_stays(tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_server import connectors
    from selfmcp_server.app import build_context
    from selfmcp_server.connectors.secrets import FileSecretStore
    from selfmcp_server.modules import vault

    monkeypatch.setenv("SELFMCP_VAULT_ENABLED", "off")
    settings = Settings(env="test", use_fakes=True, log_json=False,
                        data_dir=tmp_path / "data", public_url="http://localhost")
    ctx = build_context(settings)
    assert vault.get(ctx) is None and ctx.services.vault is None
    assert isinstance(connectors.get_module(ctx).secrets, FileSecretStore)

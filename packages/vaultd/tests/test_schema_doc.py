"""The RPC schema document and the contract table never drift apart (ADR 0040)."""

from pathlib import Path

import pytest

from selfmcp_core.contracts.vault import RPC_METHODS, schema_markdown

DOC = Path(__file__).resolve().parents[3] / "docs" / "schemas" / "vaultd-rpc.md"

pytestmark = [pytest.mark.m3, pytest.mark.vault]


def test_schema_doc_matches_contract():
    if not DOC.exists():  # image builds leave docs/ out
        pytest.skip("docs/ not present")
    assert schema_markdown() in DOC.read_text(encoding="utf-8")


def test_readme_names_every_method():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    words = set(readme.replace("`", " ").split())
    assert not [m for m in RPC_METHODS if m not in words]


def test_entry_point_refuses_to_run_without_settings(monkeypatch):
    import selfmcp_vaultd

    for name in ("SELFMCP_VAULTD_PEERS", "SELFMCP_VAULTD_DATABASE_URL", "SELFMCP_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit):
        selfmcp_vaultd.main([])

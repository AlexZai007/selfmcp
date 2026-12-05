"""ADR 0098: sign-in unlocks the vault, MCP list/detail polish, local MCP hint."""

from __future__ import annotations

from typing import Any

from selfmcp_server.panel import mcpinfo

from .conftest import PASSWORD, SAME_ORIGIN, Env


async def _sign_in_again(owner: Env) -> Any:
    owner.client.cookies.clear()
    owner.clock.advance(__import__("datetime").timedelta(seconds=31))  # a fresh TOTP step
    return await owner.client.post("/panel/login", data={"password": PASSWORD,
                                                         "totp": owner.totp},
                                   headers=SAME_ORIGIN)


async def test_sign_in_unlocks_the_vault_when_passwords_match(owner: Env) -> None:
    owner.vault.state.password = PASSWORD
    await owner.post("/panel/vault/lock")
    assert (await owner.vault.status()).locked
    r = await _sign_in_again(owner)
    assert r.status_code == 303 and "m=vault_unlocked_signin" in r.headers["location"]
    assert not (await owner.vault.status()).locked


async def test_sign_in_with_another_vault_password_shows_one_field_prompt(owner: Env) -> None:
    await owner.post("/panel/vault/lock")
    calls = len([c for c in owner.vault.state.calls if c[1] == "unlock"])
    r = await _sign_in_again(owner)
    assert r.status_code == 303 and "vault_unlocked" not in r.headers["location"]
    assert (await owner.vault.status()).locked
    home = (await owner.client.get("/panel/")).text
    assert 'id="vault-unlock"' in home and "Unlock the vault" in home
    tried = len([c for c in owner.vault.state.calls if c[1] == "unlock"])
    assert tried == calls + 1
    await _sign_in_again(owner)  # the refused password is not tried a second time
    assert len([c for c in owner.vault.state.calls if c[1] == "unlock"]) == tried


async def test_home_speaks_of_mcp_not_services(owner: Env) -> None:
    text = (await owner.get("/panel/")).text
    assert "Add MCP" in text and "Connect a service" not in text
    assert ">Services<" not in text


async def test_mcp_list_has_no_review_noise_and_explains_local_mcps(owner: Env) -> None:
    text = (await owner.get("/panel/mcp")).text
    assert "not reviewed" not in text
    assert "None recorded" not in text
    assert "helper.py report --force" in text and 'data-copy="local-report"' in text


def test_generic_descriptions_give_way_to_tool_topics() -> None:
    names = ["hz_list_servers", "hz_create_server", "hz_delete_server", "hz_list_firewalls",
             "hz_list_floating_ips", "hz_get_status"]
    for placeholder in ("Imported from a pasted npm package; not reviewed.",
                        "npm package @x/hetzner-mcp.", "Remote MCP server at a.example.",
                        "Remote MCP server at a.example; not reviewed.", ""):
        d = mcpinfo.describe({"description": placeholder}, names, "hz")
        assert d["text"] == "" and d["topics"][:2] == ["server", "firewall"], placeholder
    assert "status" in mcpinfo.describe({}, names, "hz")["topics"]
    real = mcpinfo.describe({"description": "Manage Hetzner Cloud."}, names, "hz")
    assert real == {"text": "Manage Hetzner Cloud.", "topics": []}


def test_digest_is_shown_only_when_it_is_a_hash() -> None:
    assert mcpinfo.short_digest("npm:@lazyants/hetzner-mcp-server@4.1.0") == ""
    assert mcpinfo.short_digest("sha256:" + "a" * 64) == "sha256:" + "a" * 12
    assert mcpinfo.short_digest(None) == ""


async def test_mcp_detail_puts_usage_and_secrets_before_collapsed_tools(full: Env) -> None:
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    # ADR 0101: usage on the overview, keys on Settings, tools on their own tab
    text = (await full.get(f"/panel/mcp/{svc.id}")).text
    assert "Calls per day" in text and 'class="tool-row"' not in text
    assert "Keys and secrets" in (await full.get(f"/panel/mcp/{svc.id}/settings")).text
    tools = (await full.get(f"/panel/mcp/{svc.id}/tools")).text
    assert 'data-filter="tool-row"' in tools or "No tools are listed" in tools

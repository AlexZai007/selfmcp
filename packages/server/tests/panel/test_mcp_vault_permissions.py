"""MCP, Vault and Permissions screens (ADR 0096)."""

from __future__ import annotations

import json
from typing import Any

from .conftest import Env, flash_of

# ---------------------------------------------------------------- navigation

async def test_old_urls_redirect_and_nav_has_the_new_items(owner: Env) -> None:
    r = await owner.get("/panel/connect")
    assert r.status_code == 303 and r.headers["location"] == "/panel/mcp/add"
    r = await owner.get("/panel/setup")
    assert r.status_code == 303 and r.headers["location"] == "/panel/mcp"
    home = (await owner.get("/panel/")).text
    for href in ('href="/panel/mcp"', 'href="/panel/vault"', 'href="/panel/devices"',
                 'href="/panel/skills"', 'href="/panel/share"'):
        assert href in home, href
    assert 'href="/panel/connect"' not in home
    assert 'href="/panel/permissions"' in (await owner.get("/panel/advanced")).text
    assert 'href="/panel/permissions"' in (await owner.get("/panel/advanced/security")).text


# ---------------------------------------------------------------- MCP

async def test_mcp_list_cards_and_detail(full: Env) -> None:
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    text = (await full.get("/panel/mcp")).text
    assert f'href="/panel/mcp/{svc.id}"' in text and 'href="/panel/mcp/add"' in text
    text = (await full.get(f"/panel/mcp/{svc.id}")).text
    # ADR 0101: a hub with tabs; the overview leads with real charts
    for token in ("What it does", "Calls per day", "Average time per call", "Results",
                  'class="tchart"', f'href="/panel/mcp/{svc.id}/settings"',
                  f'href="/panel/mcp/{svc.id}/logs"', f'href="/panel/mcp/{svc.id}/tools"'):
        assert token in text, token
    text = (await full.get(f"/panel/mcp/{svc.id}/settings")).text
    for token in ("Keys and secrets", "Network access", f'action="/panel/mcp/{svc.id}/remove"',
                  f'href="/panel/setup/{svc.id}"'):
        assert token in text, token
    for tab in ("tools", "inbox", "access", "logs"):
        assert (await full.get(f"/panel/mcp/{svc.id}/{tab}")).status_code == 200, tab
    logs = (await full.get(f"/panel/mcp/{svc.id}/logs")).text
    assert "qzsvc_edit" in logs and "Arguments are never stored" in logs
    assert (await full.get("/panel/mcp/u_nope")).status_code == 404


async def test_mcp_restart_stop_start_and_remove_needs_a_factor(full: Env) -> None:
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    page = f"/panel/mcp/{svc.id}"
    r = await full.post(page + "/run", {"action": "stop"})
    assert flash_of(r) == "mcp_stopped"
    if flash_of(r) == "mcp_stopped":
        text = (await full.get(page)).text
        assert ">Start<" in text
        assert flash_of(await full.post(page + "/run", {"action": "restart"})) \
            == "mcp_restarted"
    assert flash_of(await full.post(page + "/run", {"action": "dance"})) is None
    r = await full.post(page + "/remove")
    assert r.headers["location"].startswith("/panel/confirm/")
    assert (await full.mod.registry.instance(svc.id)).state != "removed"
    done = await full.approve(r)
    assert done.headers["location"] == "/panel/mcp?m=mcp_removed"
    if done.headers["location"] == "/panel/mcp?m=mcp_removed":
        assert (await full.mod.registry.instance(svc.id)).state == "removed"
        assert ("consumed", "connector.remove", svc.id) in full.approvals.log


async def test_mcp_network_and_secret_forms(full: Env) -> None:
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    page = f"/panel/mcp/{svc.id}"
    assert flash_of(await full.post(page + "/network", {"egress": "everything"})) == "mcp_bad"
    r = await full.post(page + "/network", {"egress": "allow",
                                             "hosts": "api.example.org\n\n"})
    assert flash_of(r) == "mcp_saved"
    if flash_of(r) == "mcp_saved":
        conn = await full.mod.registry.connector(svc.connector_id)
        assert conn.manifest_json["network"] == {"egress": "allow",
                                                 "hosts": ["api.example.org"]}
    secret = "-".join(["qz", "panel", "env"])
    assert flash_of(await full.post(page + "/secret", {"name": "", "value": secret})) \
        == "mcp_bad"
    r = await full.post(page + "/secret", {"name": "QZ_TOKEN", "value": secret})
    assert flash_of(r) == "mcp_secret_saved"
    assert secret not in (await full.get(page)).text


async def test_a_failure_reason_is_shown_once_as_data(full: Env) -> None:
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    page = f"/panel/mcp/{svc.id}"
    (hash_,) = full.sessions.rows
    from selfmcp_core.contracts.connectors import ConnectorError

    full.panel.problem(hash_, page, ConnectorError("<b>qz reason</b>"))
    text = (await full.get(page + "?m=mcp_run_failed")).text
    assert "<div class=\"untrusted\" data-v>&lt;b&gt;qz reason&lt;/b&gt;</div>" in text
    assert "qz reason" not in (await full.get(page + "?m=mcp_run_failed")).text


async def test_catalog_search_on_add_page(owner: Env) -> None:
    r = await owner.get("/panel/mcp/add?q=" + "x" * 200)
    assert r.status_code == 200


# ---------------------------------------------------------------- Vault

async def _add_item(owner: Env, secret: str) -> str:
    r = await owner.post("/panel/vault/add", {"title": "QzMail", "type": "login",
                                              "name0": "user", "value0": "qz@example.org",
                                              "name1": "password", "value1": secret,
                                              "tags": "mail, qz"})
    assert flash_of(r) == "vault_item_added", r.headers.get("location")
    return r.headers["location"].split("?", 1)[0]


async def test_vault_list_never_shows_values(owner: Env) -> None:
    secret = "-".join(["qz", "vault", "value"])
    page = await _add_item(owner, secret)
    text = (await owner.get("/panel/vault")).text
    assert "QzMail" in text and secret not in text
    # ADR 0101: categories, list and the item pane on one screen
    assert 'href="/panel/vault?cat=login"' in text and 'href="/panel/vault/new"' in text
    assert "QzMail" in (await owner.get("/panel/vault?q=qzmail")).text
    text = (await owner.get(page)).text
    assert secret not in text and 'name="field" value="password"' in text
    assert flash_of(await owner.post("/panel/vault/add", {"title": "x", "type": "login"})) \
        == "vault_item_bad"


async def _pin(owner: Env) -> None:
    await owner.vault.passkey_pin(owner.passkey.credential_id, owner.passkey.public_key, 0,
                                  "laptop", password="correct horse")


async def test_vault_show_needs_a_factor_and_is_shown_once(owner: Env) -> None:
    await _pin(owner)
    secret = "-".join(["qz", "shown", "once"])
    page = await _add_item(owner, secret)
    r = await owner.post(page + "/show", {"field": "password"})
    assert r.headers["location"].startswith("/panel/confirm/")
    done = await owner.approve(r)
    loc = done.headers["location"]
    assert loc.startswith(page + "?shown=")
    text = (await owner.get(loc)).text
    assert secret in text and 'data-copy="shown-value"' in text
    assert secret not in (await owner.get(loc)).text  # one view only


async def test_vault_edit_delete_restore(owner: Env) -> None:
    secret = "-".join(["qz", "edit", "me"])
    page = await _add_item(owner, secret)
    item = page.rsplit("/", 1)[1]
    # with Full access (the default) the owner's own edit needs no factor (ADR 0101)
    assert flash_of(await owner.post(page + "/edit", {"title": "QzMailX", "tags": "mail, qz"})) == \
        "vault_item_saved"
    await owner.post("/panel/permissions", {"preset": "strict"})
    assert flash_of(await owner.post(page + "/edit", {"title": "QzMailX", "tags": "mail, qz"})) \
        == "vault_nothing"
    r = await owner.post(page + "/edit", {"title": "QzMail2", "tags": "mail, qz",
                                          "remove.user": "1"})
    assert r.headers["location"].startswith("/panel/confirm/")
    assert flash_of(await owner.approve(r)) == "vault_item_saved"
    (m,) = [m for m in await owner.vault.list_meta() if m.id == item]
    assert m.title == "QzMail2" and "user" not in m.fields and "password" in m.fields
    text = (await owner.get(page + "?edit=1")).text
    assert f'action="/panel/vault/{item}/edit"' in text and "leave empty to keep" in text
    r = await owner.post(page + "/delete")
    assert flash_of(await owner.approve(r)) == "vault_item_trashed"
    text = (await owner.get("/panel/vault?cat=trash")).text
    assert "QzMail2" in text
    text = (await owner.get(page)).text
    assert f'action="/panel/vault/{item}/restore"' in text
    assert flash_of(await owner.post(page + "/restore")) == "vault_item_restored"
    assert item in [m.id for m in await owner.vault.list_meta()]


async def test_vault_unlock_form_returns_to_the_vault(owner: Env) -> None:
    await owner.vault.lock()
    text = (await owner.get("/panel/vault")).text
    assert 'action="/panel/vault/unlock"' in text and 'value="/panel/vault"' in text


# ---------------------------------------------------------------- Permissions

def _form(pol: Any, **over: str) -> dict[str, str]:
    return {"preset": pol.preset, **over}


async def test_permissions_page_and_raising_protection_saves_at_once(owner: Env) -> None:
    perms = owner.deps.permissions
    text = (await owner.get("/panel/permissions")).text
    for token in ("Full access", "Balanced", "Strict", 'name="key.vault.reveal"',
                  "Vault values"):
        assert token in text, token
    r = await owner.post("/panel/permissions", {"preset": "strict"})
    assert flash_of(r) == "perm_saved" and perms.get().preset == "strict"
    assert flash_of(await owner.post("/panel/permissions", {"preset": "nope"})) == "perm_bad"


async def test_lowering_protection_needs_a_factor(owner: Env) -> None:
    perms = owner.deps.permissions
    await owner.post("/panel/permissions", {"preset": "strict"})
    r = await owner.post("/panel/permissions", {"preset": "full"})
    assert r.headers["location"].startswith("/panel/confirm/")
    assert perms.get().preset == "strict"
    done = await owner.approve(r)
    assert perms.get().preset == "full"
    assert flash_of(done) == "perm_saved_vault"
    assert "Full access your AI acts without asking" in (await owner.get(
        "/panel/permissions")).text


async def test_vault_reveal_open_switch(owner: Env) -> None:
    await _pin(owner)
    assert not (await owner.vault.status()).reveal_open
    r = await owner.post("/panel/permissions/vault", {"open": "1"})
    assert r.headers["location"].startswith("/panel/confirm/")
    assert flash_of(await owner.approve(r)) == "perm_vault_open"
    assert (await owner.vault.status()).reveal_open
    assert "Your AI may see values" in (await owner.get("/panel/permissions")).text
    # asking again for vault values closes it without a factor
    await owner.post("/panel/permissions", {"preset": "strict"})
    assert not (await owner.vault.status()).reveal_open
    r = await owner.post("/panel/permissions/vault", {"open": "0"})
    assert flash_of(r) == "perm_vault_closed"


async def test_mcp_args_env_files_data_and_copy_forms(full: Env) -> None:
    """ADR 0100: what a local config sets, on the MCP page; secrets never shown again."""
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    page = f"/panel/mcp/{svc.id}"
    text = (await full.get(page + "/settings")).text
    for form in ("/args", "/env", "/file", "/copy"):
        assert f'action="{page}{form}"' in text
    assert flash_of(await full.post(page + "/args", {"args": "--config\n/config/a.json\n"})) \
        == "mcp_saved"
    assert flash_of(await full.post(page + "/env", {"name": "QZ_LEVEL", "value": "debug"})) \
        == "mcp_saved"
    secret = "-".join(["qz", "file", "pass", "Zx81Lm2Qw9"])
    content = json.dumps({"accounts": [{"name": "qzwork", "password": secret}]})
    r = await full.post(page + "/file", {"path": "/config/a.json", "content": content})
    assert flash_of(r) == "mcp_file_saved"
    bad = await full.post(page + "/file", {"path": "../x", "content": "y"})
    assert flash_of(bad) == "mcp_bad"
    text = (await full.get(bad.headers["location"])).text
    assert "A file goes under /config/" in text  # the reason, in plain words
    assert "/config/a.json" in text and "QZ_LEVEL" in text and secret not in text
    conf = await full.mod.run_settings.view(svc.id)
    assert conf["args"] == ["--config", "/config/a.json"]
    assert conf["files"] == [{"path": "/config/a.json", "secret": True, "content": None,
                              "set": True}]
    assert flash_of(await full.post(page + "/data/clear", {})) == "mcp_clear_confirm"
    assert flash_of(await full.post(page + "/copy", {"namespace": "9bad"})) == "bad_namespace"
    done = await full.approve(await full.post(page + "/copy", {"namespace": "qzcopy"}))
    assert "mcp_copied" in done.headers["location"]
    copy = next(i for i in await full.mod.registry.instances() if i.ns == "qzcopy")
    assert "/config/a.json" in (await full.get(f"/panel/mcp/{copy.id}/settings")).text


async def test_vault_new_item_by_type_and_direct_reveal(owner: Env) -> None:
    """ADR 0101: a clean form per type; with the vault open for reveals and Full access,
    Show and Copy need no factor; the copied value never lands in the page."""
    text = (await owner.get("/panel/vault/new?type=card")).text
    for token in ('name="f.number"', 'name="f.holder"', "Card number", 'value="card"'):
        assert token in text, token
    secret = "-".join(["qz", "card", "4242"])
    r = await owner.post("/panel/vault/add", {"title": "QzCard", "type": "card",
                                              "f.number": secret, "f.holder": "Qz Owner"})
    assert flash_of(r) == "vault_item_added"
    page = r.headers["location"].split("?", 1)[0]
    item = page.rsplit("/", 1)[1]
    owner.vault.state.reveal_open = True
    text = (await owner.get(page)).text
    assert secret not in text and 'data-vault-copy="number"' in text
    shown = await owner.post(page + "/show", {"field": "number"})
    assert shown.headers["location"].startswith(page + "?shown=")
    assert secret in (await owner.get(shown.headers["location"])).text
    got = await owner.post(page + "/copy", {"field": "number"})
    assert got.json() == {"ok": True, "value": secret}
    await owner.post("/panel/permissions", {"preset": "strict"})
    assert (await owner.post(page + "/copy", {"field": "number"})).status_code == 403
    assert (await owner.post(page + "/show", {"field": "number"})).headers[
        "location"].startswith("/panel/confirm/")
    text = (await owner.get("/panel/vault?cat=card")).text
    assert "QzCard" in text and item in text

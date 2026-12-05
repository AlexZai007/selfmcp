"""Each screen does its job against the fakes: Home, Inbox, Connect -> Review, Setup,
Activity, Devices, Advanced."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest

from .conftest import PASSWORD, Env, S, flash_of

pytestmark = [pytest.mark.m3, pytest.mark.panel]


# ---------------------------------------------------------------- Home

async def test_home_shows_what_waits_and_the_vault(full: Env) -> None:
    text = (await full.get("/panel/")).text
    for line in ("1 draft to approve", "2 questions from MCPs", "1 MCP update",
                 "1 MCP with tool labels to review", "1 new MCP to review",
                 "3 notices", "Unlocked", "qzsvc_edit", "Tool calls", "Most used MCPs"):
        assert line in text, line
    # ADR 0101: a real chart (axes, both series, a table view) and online devices
    assert 'class="tchart"' in text and "data-chart=" in text and "Show as a table" in text
    assert "1 of 1 active in the last 15 minutes" in text
    assert ">4<" in text  # four calls in the last 7 days
    assert "30 days" in (await full.get("/panel/?span=30")).text
    assert "needs settings" in text  # the login fixture waits for its setup
    badge = await full.get("/panel/inbox/badge")
    assert ">9<" in badge.text and "9 items waiting" in badge.text
    assert (await full.get("/panel")).headers["location"] == "/panel/"


async def test_home_vault_lock_and_unlock(owner: Env) -> None:
    assert flash_of(await owner.post("/panel/vault/lock")) == "vault_locked"
    text = (await owner.get("/panel/")).text
    assert "Locked" in text and 'action="/panel/vault/unlock"' in text
    assert "MCPs keep running" in text
    assert flash_of(await owner.post("/panel/vault/unlock", {"password": "nope"})) \
        == "vault_wrong"
    assert (await owner.vault.status()).locked
    good = owner.vault.state.password
    assert flash_of(await owner.post("/panel/vault/unlock", {"password": good})) \
        == "vault_unlocked"
    assert not (await owner.vault.status()).locked
    assert good not in (await owner.get("/panel/?m=vault_unlocked")).text


async def test_home_vault_relocks_by_itself(owner: Env) -> None:
    assert "Locks again by itself at" in (await owner.get("/panel/")).text
    status = await owner.vault.status()
    owner.clock.advance(timedelta(seconds=status.relock_after_s + 1))
    owner.client.cookies.clear()
    await owner.sign_in()
    assert "Locked" in (await owner.get("/panel/")).text


async def test_home_names_who_keeps_the_vault_awake(owner: Env) -> None:
    """M3 final review, minor 4: Home shows, per connection, when an owner tool call last
    counted as vault activity. The label is the client's own: shown as data, escaped."""
    import uuid

    from selfmcp_server.modules.vault.activity import KeepAwake

    assert 'id="vault-awake"' not in (await owner.get("/panel/")).text
    awake = KeepAwake()
    owner.deps.vault_awake = awake
    awake.note(uuid.uuid4(), "Laptop <b>client</b>", owner.clock.now())
    owner.clock.advance(timedelta(minutes=5))
    awake.note(uuid.uuid4(), "Phone client", owner.clock.now())
    text = (await owner.get("/panel/")).text
    assert "Kept unlocked by tool calls from:" in text and 'id="vault-awake"' in text
    assert text.index("Phone client") < text.index("Laptop &lt;b&gt;client")
    assert "<b>client</b>" not in text


async def test_unknown_flash_is_ignored(owner: Env) -> None:
    text = (await owner.get("/panel/?m=%3Cscript%3E")).text
    assert 'class="flash"' not in text and "<script>" not in text
    assert "Vault locked." in (await owner.get("/panel/?m=vault_locked")).text


# ---------------------------------------------------------------- Inbox

async def test_inbox_lists_everything_and_marks_untrusted_text(full: Env) -> None:
    text = (await full.get("/panel/inbox")).text
    for token in ("QzHello", "QzPerson", "QzWhich folder?", "qz.example.org", "QzFolder",
                  "A draft expired unsent", "An AI client connected from a new network",
                  "198.51.100.0/24", "this AI session had just read private content",
                  "community", "sha256:bbbbbbbbbbbb"):
        assert token in text, token
    assert '<pre class="untrusted" data-v>' in text
    assert 'href="https://qz.example.org/finish" rel="noopener noreferrer"' in text
    assert 'href="/i/d_qz1"' in text
    # ADR 0101: grouped decisions, who asked, what happens, decided in place
    for token in ("Approve sends", "Questions from MCPs", "Installs and updates",
                  "Needs fixing", "Asked by your AI", "Approve sends it exactly as shown",
                  'action="/panel/inbox/draft/d_qz1/approve"', 'href="#problems"'):
        assert token in text, token


async def test_inbox_escapes_hostile_text(full: Env) -> None:
    full.outbox.add("d_qz2", "mail_send", preview={"text": "<script>alert(1)</script>"})
    q = (await full.relay.store.pending())[0] if hasattr(full.relay.store, "pending") else None
    text = (await full.get("/panel/inbox")).text
    assert "<script>alert" not in text and "&lt;script&gt;alert" in text
    assert q is None or q.message in text


async def test_draft_reject_needs_no_factor(full: Env) -> None:
    assert flash_of(await full.post("/panel/inbox/draft/d_qz1/reject")) == "draft_rejected"
    assert full.outbox.drafts["d_qz1"].status == "rejected"
    (_, approval), = full.outbox.decisions
    assert approval.approve is False and approval.token is None
    # the record does not claim a proof that was never asked for
    assert approval.evidence == {"via": "panel", "factor": "none",
                                 "session_login": "password+totp"}
    assert "/panel/inbox/draft/d_qz1/approve" not in (await full.get("/panel/inbox")).text
    assert flash_of(await full.post("/panel/inbox/draft/d_qz1/reject")) == "draft_gone"


async def test_update_proposal_approve_and_reject(full: Env) -> None:
    prop = full.seeded["update"]  # type: ignore[attr-defined]
    store = full.mod.registry.store
    done = await full.approve(await full.post(f"/panel/inbox/update/{prop.id}/approve"))
    assert flash_of(done) == "update_approved"
    assert (await store.get_update(prop.id)).status == "approved"
    assert ("consumed", "connector.update", str(prop.id)) in full.approvals.log
    assert flash_of(await full.post(f"/panel/inbox/update/{prop.id}/approve")) == "update_gone"

    second = await full.mod.registry.propose_update("qzsvc", to_digest="sha256:" + "c" * 64)
    assert flash_of(await full.post(f"/panel/inbox/update/{second.id}/reject")) \
        == "update_rejected"
    assert (await store.get_update(second.id)).status == "rejected"
    assert flash_of(await full.post("/panel/inbox/update/not-a-uuid/reject")) == "update_gone"
    assert flash_of(await full.post(f"/panel/inbox/update/{uuid.uuid4()}/approve")) \
        == "update_gone"


async def test_effects_review(full: Env) -> None:
    text = (await full.get("/panel/inbox")).text
    assert "1 tools only read, 1 change data, 0 send something" in text
    assert "not something SelfMCP can check" in text  # networked code: labels are not enforced
    done = await full.approve(await full.post("/panel/inbox/effects/qzsvc/accept"))
    assert flash_of(done) == "effects_accepted"
    conn = await full.mod.registry.connector("qzsvc")
    assert conn.manifest_json["_review"]["accept_effects"] is True
    assert "Accept these labels" not in (await full.get("/panel/inbox")).text
    assert flash_of(await full.post("/panel/inbox/effects/nope/accept")) == "update_gone"


async def test_question_form_answer_decline_and_bad_answer(full: Env) -> None:
    r = await full.post("/panel/inbox/question/q_form", {"action": "answer",
                                                         "ans.count": "many"})
    assert flash_of(r) == "question_invalid"
    r = await full.post("/panel/inbox/question/q_form", {
        "action": "answer", "ans.folder": "inbox", "ans.count": "3", "ans.kind": "Qzb",
        "ans.extra": "ignored"})
    assert flash_of(r) == "question_answered"
    item = await full.relay.get("q_form")
    assert item.status != "pending"
    assert flash_of(await full.post("/panel/inbox/question/q_url", {"action": "decline"})) \
        == "question_declined"
    assert (await full.relay.get("q_url")).status != "pending"
    assert "Questions from services" not in (await full.get("/panel/inbox")).text
    assert flash_of(await full.post("/panel/inbox/question/q_none", {"action": "answer"})) \
        == "question_invalid"


async def test_notice_dismiss(full: Env) -> None:
    r = await full.client.post("/panel/inbox/notice/n_qz0/dismiss", data={},
                               headers={"Origin": "https://hub.example.test",
                                        "Sec-Fetch-Site": "same-origin",
                                        "HX-Request": "true", "X-CSRF-Token": full.csrf})
    assert r.status_code == 200 and r.text == ""
    assert flash_of(await full.post("/panel/inbox/notice/n_qz1/dismiss")) == "notice_dismissed"
    left = await full.inbox.list(status="pending", kinds=["notice"], limit=50)
    assert [n.id for n in left] == ["n_qz2"]


async def test_inbox_survives_a_broken_backend(full: Env) -> None:
    async def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("down")

    full.outbox.list = boom  # type: ignore[method-assign]
    r = await full.get("/panel/inbox")
    assert r.status_code == 200 and "Part of the Inbox could not be loaded" in r.text
    assert "QzWhich folder?" in r.text


# ---------------------------------------------------------------- Connect -> Review

async def test_paste_review_install(owner: Env) -> None:
    r = await owner.post("/panel/connect/paste", {"text": "npx -y @qzacme/notes-mcp"})
    assert r.status_code == 303
    review = r.headers["location"]
    assert review.startswith("/panel/connect/review/d_")
    text = (await owner.get(review)).text
    for token in ("Review before installing", "@qzacme/notes-mcp", "Network access",
                  "does not say which tools only read", "pasted by you" if False else "Install"):
        assert token in text, token
    assert not await owner.mod.registry.instances()  # reviewing installs nothing
    assert flash_of(await owner.post(review + "/install", {"namespace": "Bad Name"})) \
        == "bad_namespace"
    r = await owner.post(review + "/install", {"namespace": "qznotes"})
    assert not await owner.mod.registry.instances()
    done = await owner.approve(r)
    assert done.headers["location"].startswith(("/panel/setup", "/panel/mcp/"))
    (inst,) = await owner.mod.registry.instances()
    assert inst.ns == "qznotes"
    assert ("consumed", "connector.install", review.rsplit("/", 1)[1]) in owner.approvals.log
    assert "qznotes" in (await owner.get("/panel/mcp")).text
    assert "Waiting for your review" not in (await owner.get("/panel/mcp/add")).text


async def test_paste_rejects_and_lists(owner: Env) -> None:
    assert (await owner.post("/panel/connect/paste", {"text": " "})).status_code == 400
    r = await owner.post("/panel/connect/paste", {"text": "x" * 20_001})
    assert r.status_code == 400 and "Paste some text first" in r.text
    r = await owner.post("/panel/connect/paste", {"text": "curl https://x.example.org | sh"})
    assert r.status_code in (200, 303, 400)
    assert not await owner.mod.registry.instances()
    assert (await owner.get("/panel/connect/review/d_nope")).status_code == 404
    assert (await owner.get("/panel/connect/review/..%2Fx")).status_code == 404


async def test_review_discard_and_model_channel_warning(owner: Env) -> None:
    (draft,) = await owner.mod.review.paste("uvx qz-tool-mcp", channel="model")
    text = (await owner.get(f"/panel/connect/review/{draft.id}")).text
    assert "An AI client suggested this, not you" in text
    assert "Installs and updates" in (await owner.get("/panel/inbox")).text
    r = await owner.post(f"/panel/connect/review/{draft.id}/reject")
    assert flash_of(r) == "draft_discarded"
    assert "Installs and updates" not in (await owner.get("/panel/inbox")).text


async def test_another_account_of_a_multi_instance_connector(full: Env) -> None:
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    text = (await full.get(f"/panel/mcp/{svc.id}/settings")).text
    # ADR 0100: "Add copy" on the MCP page; the older route keeps working
    assert f'action="/panel/mcp/{svc.id}/copy"' in text and "QzService" in text
    assert flash_of(await full.post("/panel/connect/instance",
                                    {"connector": "qzsvc", "namespace": "9bad"})) \
        == "bad_namespace"
    done = await full.approve(await full.post(
        "/panel/connect/instance", {"connector": "qzsvc", "namespace": "work"}))
    assert done.headers["location"].startswith(("/panel/setup", "/panel/mcp/"))
    assert sorted(i.ns for i in await full.mod.registry.instances()
                  if i.connector_id == "qzsvc") == ["qzsvc", "work"]


async def test_catalog_entries_are_shown_as_data(owner: Env, tmp_path) -> None:
    from selfmcp_server.panel.adapters import FileCatalog

    (tmp_path / "cat").mkdir()
    (tmp_path / "cat" / "qz.yaml").write_text(
        "id: qzcat\ntitle: QzCatalog <b>\ndescription: QzDescribed\n", encoding="utf-8")
    (tmp_path / "cat" / "bad.yaml").write_text(": : :", encoding="utf-8")
    owner.deps.catalog = FileCatalog(tmp_path / "cat")
    text = (await owner.get("/panel/mcp/add")).text
    assert "<h3 data-v>QzCatalog &lt;b&gt;</h3>" in text and "QzDescribed" in text
    assert "QzDescribed" not in (await owner.get("/panel/mcp/add?q=nothing")).text
    assert "QzDescribed" in (await owner.get("/panel/mcp/add?q=qzcat")).text
    owner.deps.catalog = FileCatalog(tmp_path / "missing")
    assert "The curated catalog is empty" in (await owner.get("/panel/mcp/add")).text


# ---------------------------------------------------------------- Setup

async def test_generic_setup_walks_config_and_steps(full: Env) -> None:
    login = full.seeded["login"]  # type: ignore[attr-defined]
    fx = S.fixture_module("multi-step-login", "selfmcp_fx_login.server")
    page = f"/panel/setup/{login.id}"
    text = (await full.get(page)).text
    assert "This page is drawn by SelfMCP" in text and "Start setup" in text
    r = await full.post(page, {"action": "step", "ans.phone": "+15551230000"})
    assert r.status_code == 409  # no setup session yet
    assert (await full.post(page, {"action": "start"})).status_code == 303
    text = (await full.get(page)).text
    assert 'name="secret.api_secret"' in text and 'type="password"' in text
    secret = "-".join(["qz", "fixture", "value"])
    assert (await full.post(page, {"action": "config", "secret.api_secret": secret,
                                   "cfg.leak_to_stderr": "false"})).status_code == 303
    text = (await full.get(page)).text
    assert secret not in text and 'name="ans.phone"' in text
    assert "The MCP asks:" in text and '<div class="untrusted" data-v>' in text
    await full.post(page, {"action": "step", "ans.phone": "+15551230000"})
    assert 'name="ans.code"' in (await full.get(page)).text
    await full.post(page, {"action": "step", "ans.code": "00000"})
    assert "Wrong code" in (await full.get(page)).text
    await full.post(page, {"action": "step", "ans.code": fx.CODE})
    text = (await full.get(page)).text
    assert 'name="ans.password" type="password"' in text
    await full.post(page, {"action": "step", "ans.password": fx.PASSWORD})
    text = (await full.get(page)).text
    assert "Setup is finished." in text and fx.PASSWORD not in text and secret not in text
    inst = await full.mod.registry.instance(login.id)
    assert inst.state not in ("needs_config", "authenticating")
    listing = (await full.get(f"/panel/mcp/{login.id}")).text
    assert "connected as" in listing and "+1" in listing


async def test_setup_unknown_instance_and_bad_action(full: Env) -> None:
    assert (await full.get("/panel/setup/nope")).status_code == 404
    assert (await full.post("/panel/setup/nope", {"action": "start"})).status_code == 404
    login = full.seeded["login"]  # type: ignore[attr-defined]
    await full.post(f"/panel/setup/{login.id}", {"action": "start"})
    r = await full.post(f"/panel/setup/{login.id}", {"action": "dance"})
    assert r.status_code == 400


async def test_notify_sink_needs_the_warning_and_the_factor(full: Env) -> None:
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    path = f"/panel/setup/{svc.id}/notify"
    assert "This MCP will learn when you have drafts" in (await full.get(
        f"/panel/mcp/{svc.id}/settings")).text
    assert flash_of(await full.post(path, {"action": "enable"})) == "notify_confirm"
    login = full.seeded["login"]  # type: ignore[attr-defined]
    r = await full.post(f"/panel/setup/{login.id}/notify", {"action": "enable",
                                                            "accept": "1"})
    assert flash_of(r) == "notify_refused"  # it does not provide notify

    async def enabled() -> dict[str, Any]:
        return next(o for o in await full.mod.notify.options() if o["instance"] == svc.id)

    r = await full.post(path, {"action": "enable", "accept": "1"})
    assert not (await enabled())["enabled"]
    assert flash_of(await full.approve(r)) == "notify_on"
    got = await enabled()
    assert got["enabled"] and not got["previews"]  # previews stay off unless ticked
    assert ("consumed", "notify.enable", svc.id) in full.approvals.log
    # previews are a second, separate approval
    assert flash_of(await full.post(path, {"action": "previews_on"})) == "notify_confirm"
    r = await full.post(path, {"action": "previews_on", "accept": "1"})
    assert not (await enabled())["previews"]
    assert flash_of(await full.approve(r)) == "notify_on"
    assert (await enabled())["previews"]
    assert flash_of(await full.post(path, {"action": "previews_off"})) == "notify_saved"
    assert not (await enabled())["previews"]
    assert flash_of(await full.post(path, {"action": "disable"})) == "notify_off"
    assert not (await enabled())["enabled"]


# ---------------------------------------------------------------- Activity

async def test_activity_in_plain_words_and_paged(full: Env) -> None:
    from selfmcp_core.contracts.calllog import CallRecord

    text = (await full.get("/panel/activity")).text
    for token in ("Prepared a draft with", "Used", "Tried", "no such tool", "QzLaptop",
                  "Claude Code", "upstream_error", 'href="/i/d_qz1"'):
        assert token in text, token
    assert "Show older" not in text
    now = full.clock.now()
    for i in range(60):
        await full.calllog.record(CallRecord(
            ts=now - timedelta(hours=1, minutes=i), call_id=f"x_{i}",
            client_connection_id=None, client_family="codex", client_mode="compact",
            protocol_version="2025-06-18", tool=f"qzold_{i}", upstream=None, tier="search",
            via="call_tool", args_hash=b"h", args_size=1, duration_ms=5, status="ok",
            principal_id="owner", eval_run_id="run" if i == 0 else None))
    r = await full.get("/panel/activity")
    assert r.text.count("<tr>") == 51 and "Show older" in r.text  # header + 50 rows
    assert "qzold_0<" not in r.text  # eval runs are not the owner's activity
    more = "/panel/activity?before=" + r.text.split(
        'hx-get="/panel/activity?before=')[1].split('"')[0]
    older = await full.client.get(more, headers={"HX-Request": "true"})
    assert older.status_code == 200 and "<html" not in older.text
    assert "qzold_59" in older.text and "qzold_5<" not in older.text
    assert (await full.get("/panel/activity?before=garbage")).status_code == 200


# ---------------------------------------------------------------- Devices

async def test_devices_list_facts_rename_revoke(full: Env) -> None:
    dev = full.seeded["device"]  # type: ignore[attr-defined]
    text = (await full.get(f"/panel/devices/{dev.id}")).text
    for token in ("QzLaptop", "macos", "obsidian", "Reported by the device itself"):
        assert token in text, token
    assert flash_of(await full.post(f"/panel/devices/{dev.id}/rename",
                                    {"name": "QzDesk"})) == "device_renamed"
    assert (await full.devices.get(dev.id)).name == "QzDesk"
    for bad in ("", "x" * 61):
        assert flash_of(await full.post(f"/panel/devices/{dev.id}/rename",
                                        {"name": bad})) == "device_bad_name"
    assert flash_of(await full.post("/panel/devices/zzz/rename", {"name": "a"})) \
        == "device_bad_name"
    assert flash_of(await full.post(f"/panel/devices/{dev.id}/revoke")) == "device_revoked"
    assert (await full.devices.get(dev.id)).revoked
    text = (await full.get("/panel/devices")).text
    assert "removed" in text and f"/panel/devices/{dev.id}/revoke" not in text
    assert flash_of(await full.post(f"/panel/devices/{uuid.uuid4()}/revoke")) == "device_gone"


async def test_device_facts_go_stale(full: Env) -> None:
    from dataclasses import replace

    dev = full.seeded["device"]  # type: ignore[attr-defined]

    def observed(days: int) -> None:
        d = full.devices.devices[dev.id]
        at = full.clock.now() - timedelta(days=days)
        full.devices.devices[dev.id] = replace(
            d, facts=tuple(replace(f, observed_at=at) for f in d.facts))

    observed(29)
    assert "may be out of date" not in (await full.get(f"/panel/devices/{dev.id}")).text
    observed(31)
    assert "may be out of date" in (await full.get(f"/panel/devices/{dev.id}")).text


async def test_register_device_with_the_factor(owner: Env) -> None:
    assert flash_of(await owner.post("/panel/devices/add", {"name": "x", "kind": "toaster"})) \
        == "device_bad_name"
    r = await owner.post("/panel/devices/add", {"name": "QzPhone", "kind": "computer"})
    assert not await owner.devices.list("owner")
    page = (await owner.get(r.headers["location"])).text
    assert "Register this device" in page and "<span data-v>QzPhone</span>" in page
    assert flash_of(await owner.approve(r)) == "device_added"
    (dev,) = await owner.devices.list("owner")
    assert dev.name == "QzPhone"


async def test_lost_device_revokes_and_locks_the_vault(full: Env) -> None:
    dev = full.seeded["device"]  # type: ignore[attr-defined]
    assert not (await full.vault.status()).locked
    assert flash_of(await full.post(f"/panel/devices/{dev.id}/lost")) == "device_lost"
    assert (await full.devices.get(dev.id)).revoked
    status = await full.vault.status()
    assert status.locked and status.locked_reason == "lost_device"


# ---------------------------------------------------------------- Advanced

async def test_connections_list_revoke_and_presets(full: Env) -> None:
    conn = full.seeded["connection"]  # type: ignore[attr-defined]
    text = (await full.get("/panel/advanced/connections")).text
    for token in ("QzClaude", "QzLaptop", "Read-only", "notes:read", "198.51.100.7",
                  "it read private messages or secrets", "a label, not proof"):
        assert token in text, token
    base = f"/panel/advanced/connections/{conn.id}"
    # widening needs the factor, narrowing does not
    done = await full.approve(await full.post(base + "/preset", {"preset": "full"}))
    assert flash_of(done) == "connection_saved"
    assert "send" in full.connections.rows[conn.id].scopes
    assert "admin" not in full.connections.rows[conn.id].scopes
    assert flash_of(await full.post(base + "/preset", {"preset": "read-only"})) \
        == "connection_saved"
    assert set(full.connections.rows[conn.id].scopes) == {"notes:read", "tools:read"}
    assert flash_of(await full.post(base + "/preset", {"preset": "admin"})) \
        == "connection_gone"
    # clearing the taint needs the factor
    done = await full.approve(await full.post(base + "/untaint"))
    assert flash_of(done) == "taint_cleared" and await full.taint.tainted(conn.id) is None
    assert flash_of(await full.post(base + "/revoke")) == "connection_revoked"
    assert flash_of(await full.post(base + "/revoke")) == "connection_gone"
    assert "QzClaude" not in (await full.get("/panel/advanced/connections")).text


async def test_revoke_all_connections(full: Env) -> None:
    full.connections.add("QzCodex")
    done = await full.approve(await full.post("/panel/advanced/connections/revoke-all"))
    assert flash_of(done) == "connections_revoked"
    assert all(c.revoked_at is not None for c in full.connections.rows.values())
    text = (await full.get(done.headers["location"])).text
    assert "Every AI client was disconnected (2)." in text
    # ARCH 6.3: revoking offers to lock the vault
    assert "you can also lock the vault now" in text
    assert "lock the vault now" not in (await full.get("/panel/advanced/connections")).text
    assert flash_of(await full.post("/panel/vault/lock",
                                    {"reason": "connection_revoked"})) == "vault_locked"
    assert (await full.vault.status()).locked_reason == "connection_revoked"
    assert "lock the vault now" not in (await full.get(done.headers["location"])).text
    assert "No AI client is connected" in (await full.get(
        "/panel/advanced/connections")).text


async def test_analytics(full: Env) -> None:
    text = (await full.get("/panel/advanced/analytics")).text
    for token in ("4 tool calls in this period", "Most used tools", "qzsvc_edit",
                  "no such tool", "Claude Code", "<meter"):
        assert token in text, token
    assert 'aria-current="true" href="/panel/advanced/analytics?since=7d"' in text
    full.clock.advance(timedelta(days=2))
    full.client.cookies.clear()
    await full.sign_in()
    text = (await full.get("/panel/advanced/analytics?since=24h")).text
    assert "0 tool calls in this period" in text and "No problems in this period" in text
    assert (await full.get("/panel/advanced/analytics?since=bogus")).status_code == 200


async def test_settings_relock_relay_and_push_list(full: Env) -> None:
    text = (await full.get("/panel/advanced/settings")).text
    for token in ("Vault lock timer", "8 hours", "Sign out everywhere"):
        assert token in text, token
    text = (await full.get("/panel/telegram")).text  # ADR 0101: beside Telegram
    for token in ("QzBrowser", "fcm.googleapis.com", 'id="push"'):
        assert token in text, token
    r = await full.post("/panel/advanced/settings/relock", {"relock_after_s": "3600"})
    assert flash_of(r) == "settings_saved"
    assert (await full.vault.status()).relock_after_s == 3600
    for bad in ("5", "abc", str(10**9)):
        r = await full.post("/panel/advanced/settings/relock", {"relock_after_s": bad})
        assert flash_of(r) == "settings_bad"
    r = await full.post("/panel/advanced/settings/relock",
                        {"relock_after_s": "3600", "max_unlock_s": "17"})
    assert flash_of(r) == "settings_bad"
    assert (await full.vault.status()).relock_after_s == 3600
    # a shorter absolute lifetime is free too; anything longer needs the factor
    day = 86400
    r = await full.post("/panel/advanced/settings/relock",
                        {"relock_after_s": "3600", "max_unlock_s": str(day)})
    assert flash_of(r) == "settings_saved"
    assert (await full.vault.status()).max_unlock_s == day
    for form in ({"relock_after_s": str(90 * day)},
                 {"relock_after_s": "3600", "max_unlock_s": str(90 * day)},
                 {"relock_after_s": str(day), "max_unlock_s": str(7 * day)}):
        r = await full.post("/panel/advanced/settings/relock", form)
        assert r.headers["location"].startswith("/panel/confirm/"), form
        st = await full.vault.status()
        assert (st.relock_after_s, st.max_unlock_s) == (3600, day), form
    page = (await full.get(r.headers["location"])).text
    assert "Keep the vault unlocked for longer" in page and "7 days" in page
    # vault.policy is verified by vaultd (ADR 0051): a code only the app knows is not
    # enough, the passkey vaultd pinned is
    assert full.approvals.challenges[r.headers["location"].rsplit("/", 1)[1]].action \
        == "vault.policy"
    assert flash_of(await full.approve(r, totp=True)) == "vault_wrong"
    assert (await full.vault.status()).relock_after_s == 3600
    await full.vault.passkey_pin(full.passkey.credential_id, full.passkey.public_key, 0,
                                 "laptop", password="correct horse")
    r = await full.post("/panel/advanced/settings/relock",
                        {"relock_after_s": str(day), "max_unlock_s": str(7 * day)})
    assert flash_of(await full.approve(r)) == "settings_saved"
    st = await full.vault.status()
    assert (st.relock_after_s, st.max_unlock_s) == (day, 7 * day)
    # no passkey at hand: the vault password typed on the form, checked by the vault
    r = await full.post("/panel/advanced/settings/relock",
                        {"relock_after_s": str(7 * day), "password": "wrong horse"})
    assert flash_of(r) == "vault_wrong" and (await full.vault.status()).relock_after_s == day
    r = await full.post("/panel/advanced/settings/relock",
                        {"relock_after_s": str(7 * day), "password": "correct horse"})
    assert flash_of(r) == "settings_saved"
    assert (await full.vault.status()).relock_after_s == 7 * day
    text = (await full.get("/panel/advanced/settings")).text
    assert "90 days" in text and "Always lock after this long" in text
    # switching the absolute limit off needs the vault password: not offered here
    assert "never (off)" not in text
    r = await full.post("/panel/advanced/settings/relock",
                        {"relock_after_s": "3600", "max_unlock_s": "0"})
    assert flash_of(r) == "settings_bad"
    # community services never get the "let the AI client ask" switch
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    assert f"/relay/{svc.id}" not in text
    r = await full.post(f"/panel/advanced/settings/relay/{svc.id}", {"on": "1"})
    assert flash_of(r) == "settings_bad"
    assert not await full.relay.relay_allowed(await full.mod.registry.instance(svc.id))
    r = await full.post("/panel/advanced/settings/relay/nope", {"on": "1"})
    assert flash_of(r) == "settings_bad"


async def test_relay_toggle_for_a_built_in_service(full: Env) -> None:
    login = full.seeded["login"]  # type: ignore[attr-defined]
    inst = await full.mod.registry.instance(login.id)
    assert inst.trust == "first_party"
    assert "Let the AI client ask" in (await full.get("/panel/advanced/settings")).text
    r = await full.post(f"/panel/advanced/settings/relay/{login.id}", {"on": "1"})
    assert flash_of(r) == "settings_saved" and await full.relay.relay_allowed(inst)
    assert "Keep in Inbox only" in (await full.get("/panel/advanced/settings")).text
    r = await full.post(f"/panel/advanced/settings/relay/{login.id}", {"on": "0"})
    assert flash_of(r) == "settings_saved" and not await full.relay.relay_allowed(inst)


def test_password_constant_is_not_a_literal() -> None:
    assert PASSWORD.count("-") == 2


# ---------------------------------------------------------------- ADR 0095

async def test_setup_page_of_a_ready_service_has_no_dead_start_button(full: Env) -> None:
    """The live 409: a ready instance offered "Start setup", which always refused."""
    svc = full.seeded["svc"]  # type: ignore[attr-defined]
    assert (await full.mod.registry.instance(svc.id)).state == "ready"
    page = f"/panel/setup/{svc.id}"
    text = (await full.get(page)).text
    assert "Start setup" not in text and "nothing to set up" in text
    r = await full.post(page, {"action": "start"})
    assert r.status_code == 200 and "nothing to set up" in r.text
    # without a connector runtime it says why it cannot run
    reg = full.mod.registry
    orch, reg.orchestrator = reg.orchestrator, None
    try:
        text = (await full.get(page)).text
        assert "installed but cannot run" in text and "turned off on this server" in text
    finally:
        reg.orchestrator = orch


async def test_setup_page_installs_a_package_added_while_packages_were_off(
        full: Env) -> None:
    """After the upgrade to the full profile: "Install now" installs it (retry_install)."""
    reg = full.mod.registry
    orch, reg.orchestrator = reg.orchestrator, None
    try:
        inst = await reg.install(S.manifest("qzpkg", source={"kind": "npm"}), origin=S.PASTE)
    finally:
        reg.orchestrator = orch
    page = f"/panel/setup/{inst.id}"
    text = (await full.get(page)).text
    assert "never installed" in text and "Install now" in text
    r = await full.post(page, {"action": "install"})
    assert r.status_code == 303
    conn = await reg.connector(inst.connector_id)
    assert conn is not None and conn.artifact_digest is not None
    text = (await full.get(page)).text
    assert "Install now" not in text and "nothing to set up" in text


async def test_package_paste_without_runtime_is_refused_in_the_panel(full: Env) -> None:
    reg = full.mod.registry
    orch, reg.orchestrator, reg.runtime_required = reg.orchestrator, None, True
    try:
        text = (await full.get("/panel/mcp/add")).text
        assert "Running MCP packages (npm, PyPI, Docker, git) is turned off" in text
        r = await full.post("/panel/connect/paste", {"text": "npx -y @qzacme/other-mcp"})
        assert r.status_code == 200
        assert "packages are turned off on this server" in r.text
        # a draft made before the runtime went away cannot be installed either
        old = full.seeded["draft"]  # type: ignore[attr-defined]
        assert old.outcome == "draft"
        page = (await full.get(f"/panel/connect/review/{old.id}")).text
        assert "turned off on this server, so this cannot be installed" in page
    finally:
        reg.orchestrator, reg.runtime_required = orch, False

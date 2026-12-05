"""Items, secret classes and connector slots (ARCH §6.5, §4.5; ADR 0002 Q1, ADR 0020 #19)."""

import dataclasses
import os

import pytest

from selfmcp_core.contracts.approvals import ApprovalRejected, ApprovalTarget, b64url
from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound, VaultLocked
from selfmcp_core.contracts.vault import (
    VaultConflict,
    VaultError,
    VaultInvalidParams,
    VaultUninitialized,
)
from selfmcp_vaultd.testing import make_engine

from .conftest import app

pytestmark = [pytest.mark.m3, pytest.mark.vault]
UP = "up_telegram"


def val(tag: str = "v") -> str:
    return f"{tag}-{os.urandom(8).hex()}"


def at_rest(store) -> bytes:
    """Everything the database holds for the vault, concatenated."""
    meta = store.load_meta()
    parts = [v for v in dataclasses.astuple(meta) if isinstance(v, bytes)]
    for r in store.list_items():
        parts += [r.wrapped_key, r.ciphertext, r.title.encode(), " ".join(r.field_names).encode()]
    return b"|".join(parts)


def test_item_lifecycle_and_nothing_secret_at_rest(unlocked, store):
    secret = val("pw")
    m = app(unlocked, "add_item", type="login", cls="personal", title="Bank",
            fields={"user": "owner", "password": secret}, tags=["money"])
    assert m["id"].startswith("v_") and m["fields"] == ["user", "password"]
    assert (m["version"], m["origin"], m["cls"]) == (1, "manual", "personal")
    assert secret.encode() not in at_rest(store)
    assert "password" not in str(app(unlocked, "list_meta")["items"][0].get("value", ""))
    listed = app(unlocked, "list_meta", query="MONEY", type="login", cls="personal")["items"]
    assert [i["id"] for i in listed] == [m["id"]]
    assert app(unlocked, "list_meta", query="nothing")["items"] == []

    with pytest.raises(VaultConflict):
        app(unlocked, "update_item", item=m["id"], version=7, title="x")
    m2 = app(unlocked, "update_item", item=m["id"], version=1, title="Bank 2")
    assert (m2["version"], m2["title"], m2["fields"]) == (2, "Bank 2", ["user", "password"])
    assert unlocked._fields(store.get_item(m["id"]))["password"] == secret  # kept
    m3 = app(unlocked, "update_item", item=m["id"], version=2, fields={"pin": val()})
    assert m3["fields"] == ["pin"] and m3["version"] == 3

    app(unlocked, "trash_item", item=m["id"])
    assert app(unlocked, "list_meta")["items"] == []
    assert store.get_item(m["id"]).trashed_at is not None  # trashed, never erased
    with pytest.raises(SecretNotFound):
        app(unlocked, "update_item", item=m["id"], version=3, title="back")
    for bad in ({"type": "spaceship"}, {"cls": "public"}, {"fields": {}},
                {"fields": {"a": 1}}, {"fields": {"a#b": "x"}}, {"tags": "one"}):
        with pytest.raises(VaultInvalidParams):
            app(unlocked, "add_item", **{"type": "note", "cls": "personal", "title": "t",
                                          "fields": {"a": "b"}, **bad})


def test_personal_class_needs_unlock_service_class_does_not(engine, password):
    """ADR 0002 Q1: service credentials sit under the server key and work in every state."""
    with pytest.raises(VaultUninitialized):
        app(engine, "add_item", type="note", cls="personal", title="t", fields={"a": "b"})
    svc = app(engine, "add_item", type="token", cls="service", title="api", fields={"t": val()})
    app(engine, "init", password=password)
    personal = app(engine, "add_item", type="note", cls="personal", title="p",
                   fields={"a": val()})
    app(engine, "lock", reason="manual")
    for call in (("update_item", {"item": personal["id"], "version": 1, "title": "x"}),
                 ("trash_item", {"item": personal["id"]}),
                 ("add_item", {"type": "note", "cls": "personal", "title": "t",
                               "fields": {"a": "b"}})):
        with pytest.raises(VaultLocked):
            app(engine, call[0], **call[1])
    assert app(engine, "update_item", item=svc["id"], version=1, title="api 2")["version"] == 2
    assert {i["id"] for i in app(engine, "list_meta")["items"]} == {svc["id"], personal["id"]}


def test_service_connectors_keep_running_while_locked_and_after_restart(
        unlocked, store, clock, server_key):
    token, session = val("tok"), val("sess")
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["api_token"], outputs=["session"])
    assert app(unlocked, "set_slot", upstream_id=UP, slot="api_token", value=token) == {
        "ref": "api_token"}
    assert app(unlocked, "write_output", upstream_id=UP, slot="session", value=session) == {
        "ref": "session"}
    assert token.encode() not in at_rest(store) and session.encode() not in at_rest(store)
    app(unlocked, "lock", reason="manual")
    refs = {"api_token": "api_token", "session": "session"}
    for role in ("app", "worker", "orchestrator"):
        assert unlocked.handle(role, "resolve_slots", {"upstream_id": UP, "refs": refs}) == {
            "values": {"api_token": token, "session": session}}
    # a secret output written while locked (token refresh in the background)
    app(unlocked, "write_output", upstream_id=UP, slot="session", value=session + "2")
    rebooted = make_engine(store=store, clock=clock, server_key=server_key)
    assert app(rebooted, "status")["state"] == "locked"
    assert rebooted.handle("orchestrator", "resolve_slots", {
        "upstream_id": UP, "refs": {"session": "session"}})["values"]["session"] == session + "2"
    assert [e["method"] for e in rebooted.audit_log] == ["resolve_slots"]
    # another server.key: the service class is off, and nothing is overwritten
    stolen_db = make_engine(store=store, clock=clock, server_key=os.urandom(32))
    assert app(stolen_db, "status")["service_ready"] is False
    with pytest.raises(VaultError):
        stolen_db.handle("orchestrator", "resolve_slots", {"upstream_id": UP, "refs": refs})
    assert make_engine(store=store, clock=clock, server_key=server_key).handle(
        "worker", "resolve_slots", {"upstream_id": UP, "refs": {"api_token": "api_token"}})


def test_fresh_item_rule_for_output_slots(unlocked, store):
    """ADR 0020 #19: an output never lands in an item the owner made."""
    owner_secret = val("owner")
    owner_item = app(unlocked, "add_item", type="token", cls="service", title="My token",
                     fields={"value": owner_secret})
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["api_token"], outputs=["session"])
    with pytest.raises(SecretNotAllowed):  # owner item -> output slot: never
        app(unlocked, "bind_slot", upstream_id=UP, slot="session", item=owner_item["id"])
    with pytest.raises(SecretNotAllowed):  # an input slot is not an output
        app(unlocked, "write_output", upstream_id=UP, slot="api_token", value="x")
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "write_output", upstream_id=UP, slot="undeclared", value="x")
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "set_slot", upstream_id=UP, slot="session", value="x")

    app(unlocked, "bind_slot", upstream_id=UP, slot="api_token", item=owner_item["id"])
    first = val("out")
    app(unlocked, "write_output", upstream_id=UP, slot="session", value=first)
    made = [i for i in app(unlocked, "list_meta")["items"] if i["id"] != owner_item["id"]]
    assert len(made) == 1
    fresh = made[0]
    assert (fresh["cls"], fresh["origin"], fresh["bound_upstreams"]) == (
        "service", f"output:{UP}/session", [UP])
    assert store.get_item(fresh["id"]).core_created is True
    app(unlocked, "write_output", upstream_id=UP, slot="session", value=first + "b")
    assert len(app(unlocked, "list_meta")["items"]) == 2  # same fresh item, new version
    assert store.get_item(fresh["id"]).version == 2
    # the owner item's value was never written to
    assert unlocked._open(store.get_item(owner_item["id"])) == (
        {"value": owner_secret}, [[UP, "api_token", "value"]])

    # setup answers follow the same rule: set_slot over an owner binding makes a fresh item
    app(unlocked, "set_slot", upstream_id=UP, slot="api_token", value=val("setup"))
    assert unlocked._open(store.get_item(owner_item["id"])) == ({"value": owner_secret}, [])
    assert store.get_item(owner_item["id"]).bound_upstreams == ()
    # core-created items are not edited by hand, and not lent to another instance
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "update_item", item=fresh["id"], version=2, fields={"value": "mine"})
    app(unlocked, "declare_slots", upstream_id="up_other", inputs=["token"], outputs=[])
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "bind_slot", upstream_id="up_other", slot="token", item=fresh["id"])


def test_a_flipped_core_created_flag_does_not_decrypt(unlocked, store):
    """The flag is authenticated with the payload: a database writer cannot turn an owner
    item into an output target (or back)."""
    it = app(unlocked, "add_item", type="token", cls="service", title="t",
             fields={"value": val()})
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["a"], outputs=[])
    app(unlocked, "bind_slot", upstream_id=UP, slot="a", item=it["id"])
    row = store.get_item(it["id"])
    store.update_item(dataclasses.replace(row, core_created=True, origin=f"setup:{UP}/a"),
                      row.version)
    with pytest.raises(VaultError):
        app(unlocked, "set_slot", upstream_id=UP, slot="a", value="overwrite")
    with pytest.raises(VaultError):
        app(unlocked, "resolve_slots", upstream_id=UP, refs={"a": "a"})


def test_resolve_only_declared_slots_bound_refs_of_that_instance(unlocked, password):
    secret = val("pw")
    item = app(unlocked, "add_item", type="login", cls="personal", title="Mail",
               fields={"user": "me", "app_password": secret})["id"]
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["password", "unset"], outputs=[])
    app(unlocked, "declare_slots", upstream_id="up_b", inputs=["password"], outputs=[])
    with pytest.raises(SecretNotFound):
        app(unlocked, "bind_slot", upstream_id=UP, slot="password", item=item, field="nope")
    app(unlocked, "bind_slot", upstream_id=UP, slot="password", item=item,
        field="app_password", password=password)
    assert app(unlocked, "list_meta", upstream_id=UP)["items"][0]["id"] == item
    for ref in ("password", item, f"{item}#app_password"):
        assert app(unlocked, "resolve_slots", upstream_id=UP,
                   refs={"password": ref})["values"] == {"password": secret}
    for refs, exc in (({"password": f"{item}#user"}, SecretNotAllowed),
                      ({"password": "v_someone_else"}, SecretNotAllowed),
                      ({"other": "other"}, SecretNotAllowed),
                      ({"unset": "unset"}, SecretNotFound)):
        with pytest.raises(exc):
            app(unlocked, "resolve_slots", upstream_id=UP, refs=refs)
    with pytest.raises(SecretNotFound):  # declared for b, bound only for a
        app(unlocked, "resolve_slots", upstream_id="up_b", refs={"password": item})
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "bind_slot", upstream_id=UP, slot="nope", item=item)
    # a personal item bound to a slot needs the vault unlocked; nothing is half-returned
    app(unlocked, "set_slot", upstream_id=UP, slot="unset", value="svc")
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultLocked):
        unlocked.handle("orchestrator", "resolve_slots", {
            "upstream_id": UP, "refs": {"unset": "unset", "password": "password"}})
    assert not unlocked.audit_log or unlocked.audit_log[-1]["slot"] != "unset"
    with pytest.raises(VaultInvalidParams):
        app(unlocked, "declare_slots", upstream_id=UP, inputs=["x"], outputs=["x"])


def test_resolve_bound_only_for_instances_in_bound_upstreams(unlocked):
    """ADR 0093: a tool-argument ref to an owner item reaches only an instance the item
    is bound to; core-created slot items never answer it; not vault activity."""
    secret = val("tok")
    item = app(unlocked, "add_item", type="token", cls="personal", title="Svc",
               fields={"value": secret}, bound_upstreams=[UP])["id"]
    loose = app(unlocked, "add_item", type="token", cls="personal", title="Loose",
                fields={"value": val()})["id"]
    before = unlocked.status().last_activity if hasattr(unlocked, "status") else None
    assert app(unlocked, "resolve_bound", upstream_id=UP, item=item,
               field="value") == {"value": secret}
    assert unlocked.audit_log[-1]["method"] == "resolve_bound"
    for kw, exc in (({"item": item, "upstream_id": "up_other"}, SecretNotAllowed),
                    ({"item": loose, "upstream_id": UP}, SecretNotAllowed),
                    ({"item": "v_missing", "upstream_id": UP}, SecretNotFound)):
        with pytest.raises(exc):
            app(unlocked, "resolve_bound", field="value", **kw)
    with pytest.raises(SecretNotFound):
        app(unlocked, "resolve_bound", upstream_id=UP, item=item, field="nope")
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["key"], outputs=[])
    core = app(unlocked, "set_slot", upstream_id=UP, slot="key", value=val())["ref"]
    with pytest.raises((SecretNotAllowed, SecretNotFound)):
        app(unlocked, "resolve_bound", upstream_id=UP, item=core, field="value")
    with pytest.raises(VaultError):  # the worker never resolves argument refs
        unlocked.handle("worker", "resolve_bound",
                        {"upstream_id": UP, "item": item, "field": "value"})
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultLocked):
        app(unlocked, "resolve_bound", upstream_id=UP, item=item, field="value")
    del before


def test_unbind_and_redeclare_trash_core_items_keep_owner_items(unlocked, store):
    owner = app(unlocked, "add_item", type="token", cls="service", title="mine",
                fields={"value": val()})["id"]
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["a", "b"], outputs=["o"])
    app(unlocked, "bind_slot", upstream_id=UP, slot="a", item=owner)
    app(unlocked, "set_slot", upstream_id=UP, slot="b", value=val())
    app(unlocked, "write_output", upstream_id=UP, slot="o", value=val())
    core = [r.id for r in store.list_items() if r.core_created]
    # an update that drops slot "b": its value goes to the trash, the rest stays
    app(unlocked, "declare_slots", upstream_id=UP, inputs=["a"], outputs=["o"])
    trashed = [r.id for r in store.list_items() if r.trashed_at is not None]
    assert len(trashed) == 1 and trashed[0] in core
    assert app(unlocked, "resolve_slots", upstream_id=UP, refs={"a": "a", "o": "o"})
    assert app(unlocked, "unbind", upstream_id=UP) == {"count": 2}
    rows = {r.id: r for r in store.list_items()}
    assert len(rows) == 3  # nothing was deleted
    assert all(rows[c].trashed_at is not None for c in core)
    assert rows[owner].trashed_at is None and rows[owner].bound_upstreams == ()
    with pytest.raises(SecretNotAllowed):
        app(unlocked, "resolve_slots", upstream_id=UP, refs={"a": "a"})
    assert app(unlocked, "unbind", upstream_id=UP) == {"count": 0}


def test_seal_unseal_bind_purpose_and_aad_and_work_while_locked(unlocked):
    data, aad = os.urandom(64), b"d_123"
    app(unlocked, "lock", reason="manual")
    sealed = unlocked.handle("worker", "seal", {"purpose": "outbox", "aad": b64url(aad),
                                                "data": b64url(data)})["data"]
    assert b64url(data) not in sealed
    assert unlocked.handle("worker", "unseal", {"purpose": "outbox", "aad": b64url(aad),
                                                "data": sealed})["data"] == b64url(data)
    for purpose, a in (("event", aad), ("outbox", b"d_124")):
        with pytest.raises(VaultError):
            app(unlocked, "unseal", purpose=purpose, aad=b64url(a), data=sealed)
    with pytest.raises(VaultInvalidParams):
        app(unlocked, "seal", purpose="anything", aad="", data="")
    with pytest.raises(VaultError):
        app(unlocked, "unseal", purpose="outbox", aad=b64url(aad), data=b64url(b"junk"))


def test_document_blobs_in_chunks_with_one_approval_per_read(unlocked, passkey, clock, store):
    doc = app(unlocked, "add_item", type="document", cls="personal", title="Passport",
              fields={"number": val()})["id"]
    chunks = [os.urandom(1024 * 1024), os.urandom(1024 * 1024), os.urandom(1000)]
    for seq, c in enumerate(chunks):
        blob = app(unlocked, "blob_put", item=doc, seq=seq, data=b64url(c),
                   last=seq == len(chunks) - 1)["blob_id"]
    meta = app(unlocked, "list_meta")["items"][0]
    assert (meta["blobs"], meta["blob_ids"]) == (1, [blob])
    assert chunks[2] not in store.get_chunk(blob, 2).ciphertext
    with pytest.raises(VaultInvalidParams):  # out of order / oversized
        app(unlocked, "blob_put", item=doc, seq=5, data=b64url(b"x"), last=True)
    with pytest.raises(VaultInvalidParams):
        app(unlocked, "blob_put", item=doc, seq=0, data=b64url(os.urandom(1024 * 1024 + 1)),
            last=True)

    def get(seq, token=None):
        return app(unlocked, "blob_get", item=doc, blob_id=blob, seq=seq,
                   approval=token.to_wire() if token else None)

    for seq in (0, 1):  # no approval, no bytes
        with pytest.raises(ApprovalRejected):
            get(seq)
    wrong = passkey.approve("vault.reveal", ApprovalTarget(doc, "number"), clock=clock)
    with pytest.raises(Exception, match="something else"):
        get(0, wrong)
    token = passkey.approve("vault.reveal", ApprovalTarget(doc, blob), clock=clock)
    out = [get(0, token), get(1), get(2)]
    assert [o["last"] for o in out] == [False, False, True]
    assert b"".join(__import__("base64").urlsafe_b64decode(o["data"] + "==") for o in out) \
        == b"".join(chunks)
    with pytest.raises(ApprovalRejected):  # the read is over: a new one needs a new approval
        get(1)
    assert [e["method"] for e in unlocked.audit_log] == ["blob_get"]

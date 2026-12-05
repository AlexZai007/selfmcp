"""``/i/<id>``: what the page shows, what a POST needs, and that every kind of approval
ends in the owning module (ARCH §7.1; PLAN M3 acceptance for WS-Approve)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts.approvals import PasskeyProof

pytestmark = [pytest.mark.m3, pytest.mark.approvals]
MODULES = ("selfmcp_server.devices", "selfmcp_server.connectors")
SAME = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}


def support() -> Any:
    name = "selfmcp_connectors_test_support"
    if name not in sys.modules:
        path = Path(__file__).parents[1] / "connectors" / "support.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def connectors(h: Any) -> Any:
    from selfmcp_server.connectors import get_module

    return get_module(h.ctx)


# ------------------------------------------------------------------ the page itself

def test_page_shows_preview_and_is_locked_down(h: Any) -> None:
    h.enroll()
    d = h.outbox.add(title="Send via Work mail")
    r = h.client.get(f"/i/{d.id}")
    assert r.status_code == 200
    assert "Send via Work mail" in r.text and "mail_send" in r.text
    assert "&lt;b&gt;hello&lt;/b&gt;" in r.text and "<b>hello" not in r.text  # escaped
    assert "Send with passkey" in r.text and "authenticator code" in r.text
    assert 'type="password"' not in r.text and "assword" not in r.text  # ARCH §6.3
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "script-src 'nonce-" in csp
    assert "style-src 'unsafe-inline'; img-src data:; connect" in csp
    assert "'unsafe-eval'" not in csp and "script-src 'unsafe-inline'" not in csp
    assert r.headers["cache-control"] == "no-store" and r.headers["x-frame-options"] == "DENY"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert h.outbox.approvals == []  # GET never acts


def test_secure_origin_uses_host_prefixed_cookie(make_harness: Any) -> None:
    h = make_harness(public_url="https://hub.example.test")
    d = h.outbox.add()
    r = h.client.get(f"/i/{d.id}")
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-selfmcp_approve=") and "Secure" in cookie
    assert "Path=/;" in cookie or cookie.rstrip().endswith("Path=/")


def test_unknown_decided_and_expired_items_look_the_same(h: Any) -> None:
    from datetime import timedelta

    gone = [h.client.get("/i/d_nope"), h.client.get("/i/" + "x" * 200),
            h.client.get("/i/u_not-a-uuid"), h.client.get("/i/a_missing")]
    d = h.outbox.add()
    d.status = "sent"
    gone.append(h.client.get(f"/i/{d.id}"))
    e = h.outbox.add()
    h.clock.advance(timedelta(hours=25))
    gone.append(h.client.get(f"/i/{e.id}"))
    assert {r.status_code for r in gone} == {404}
    assert len({r.text for r in gone}) == 1


# ------------------------------------------------------------------ what a POST needs

def test_cross_site_post_is_rejected(h: Any) -> None:
    key = h.enroll()
    d = h.outbox.add()
    page = h.open(d.id)
    body = {"challenge": page["challenge"], "csrf": page["csrf"], "decision": "approve",
            "credential": key.get(page["publicKey"])}
    for headers in ({}, {"Origin": "https://evil.example.test", "Sec-Fetch-Site": "cross-site"},
                    {"Origin": "http://localhost", "Sec-Fetch-Site": "same-site"},
                    {"Origin": "http://localhost:81", "Sec-Fetch-Site": "same-origin"},
                    {"Sec-Fetch-Site": "same-origin"}):
        r = h.client.post(f"/i/{d.id}", json=body, headers=headers)
        assert r.status_code == 403, headers
    assert h.outbox.approvals == [] and d.status == "pending"
    assert h.client.post(f"/i/{d.id}", json=body, headers=SAME).json()["ok"] is True


def test_csrf_token_is_bound_to_cookie_and_challenge(h: Any, make_harness: Any) -> None:
    key = h.enroll()
    d = h.outbox.add()
    page = h.open(d.id)
    cred = key.get(page["publicKey"])
    post = {"challenge": page["challenge"], "decision": "approve", "credential": cred}
    assert h.client.post(f"/i/{d.id}", json=post, headers=SAME).status_code == 403
    other = h.open(d.id)  # a token minted for another challenge of the same browser
    r = h.client.post(f"/i/{d.id}", json={**post, "csrf": other["csrf"]}, headers=SAME)
    assert r.status_code == 403
    sid = h.client.cookies.get("selfmcp_approve")
    h.client.cookies.clear()  # the token without its cookie (another browser)
    r = h.client.post(f"/i/{d.id}", json={**post, "csrf": page["csrf"]}, headers=SAME)
    assert r.status_code == 403
    h.client.cookies.set("selfmcp_approve", "attacker-chosen")
    r = h.client.post(f"/i/{d.id}", json={**post, "csrf": page["csrf"]}, headers=SAME)
    assert r.status_code == 403 and h.outbox.approvals == []
    h.client.cookies.clear()
    h.client.cookies.set("selfmcp_approve", sid)
    r = h.client.post(f"/i/{d.id}", json={**post, "csrf": page["csrf"]}, headers=SAME)
    assert r.status_code == 200 and r.json()["status"] == "sent"


def test_pressing_a_button_cannot_approve(h: Any) -> None:
    """What a notify sink, or a model driving a browser, can do: open the deep link and
    press. Without a proof nothing is approved (PLAN M3 acceptance)."""
    h.enroll()
    d = h.outbox.add()
    page = h.open(d.id)  # the sink's button opens this
    base = {"challenge": page["challenge"], "csrf": page["csrf"], "decision": "approve"}
    tries = [base, {**base, "approved": True, "method": "passkey"},
             {**base, "credential": "yes"}, {**base, "totp": "   "},
             {**base, "credential": {"id": "x", "response": {"uv": True}}},
             {**base, "totp": "000000"}]
    codes = [h.client.post(f"/i/{d.id}", json=b, headers=SAME).status_code for b in tries]
    assert codes == [400, 400, 400, 400, 403, 403]
    r = h.client.post(f"/i/{d.id}", data=base, headers=SAME)  # the no-script form, no code
    assert r.status_code == 400 and "Not approved" in r.text
    for method in ("put", "patch", "delete"):
        assert getattr(h.client, method)(f"/i/{d.id}", headers=SAME).status_code == 405
    assert h.client.get(f"/i/{d.id}?decision=approve&approved=1").status_code == 200
    assert h.outbox.approvals == [] and d.status == "pending"


def test_wrong_decision_bad_body_and_reuse(h: Any) -> None:
    key = h.enroll()
    d = h.outbox.add()
    page = h.open(d.id)
    cred = key.get(page["publicKey"])
    body = {"challenge": page["challenge"], "csrf": page["csrf"], "credential": cred}
    assert h.client.post(f"/i/{d.id}", json={**body, "decision": "maybe"},
                         headers=SAME).status_code == 400
    assert h.client.post(f"/i/{d.id}", content=b"[1]", headers={
        **SAME, "Content-Type": "application/json"}).status_code == 400
    assert h.client.post(f"/i/{d.id}", content=b"x" * 70000, headers={
        **SAME, "Content-Type": "application/json"}).status_code == 400
    ok = h.client.post(f"/i/{d.id}", json={**body, "decision": "approve"}, headers=SAME)
    assert ok.status_code == 200
    d2 = h.outbox.add()
    # the same page and assertion offered for another draft: the draft id is in the challenge
    r = h.client.post(f"/i/{d2.id}", json={**body, "decision": "approve"}, headers=SAME)
    assert r.status_code == 409 and d2.status == "pending"
    assert len(h.outbox.approvals) == 1


# ------------------------------------------------------------------ drafts

def test_draft_approved_with_passkey(h: Any) -> None:
    key = h.enroll()
    d = h.outbox.add()
    r = h.decide(d.id, key)
    assert r.status_code == 200 and r.json() == {
        "ok": True, "message": "Sent.", "status": "sent", "next": None}
    (draft_id, approval), = h.outbox.approvals
    assert draft_id == d.id and approval.approve and approval.method == "passkey"
    assert approval.token.covers("draft.approve", d.id)
    assert approval.evidence["credential_id"] == key.id
    from selfmcp_core.contracts.approvals import ApprovalUsed

    with pytest.raises(ApprovalUsed):  # consumed before the outbox acted
        h.call(h.mod.service.consume, approval.token, "draft.approve", d.id)
    assert h.client.get(f"/i/{d.id}").status_code == 404


def test_outbox_that_consumes_the_token_itself(h: Any) -> None:
    """The real outbox consumes inside ``approve``; it must get the token still usable."""
    key = h.enroll()
    seen: list[str] = []
    plain = h.outbox.approve

    async def approve(draft_id: str, approval: Any) -> None:
        await h.mod.service.consume(approval.token, "draft.approve", draft_id)
        seen.append(draft_id)
        await plain(draft_id, approval)

    h.outbox.approve = approve
    d = h.outbox.add()
    r = h.decide(d.id, key)
    assert r.status_code == 200 and r.json()["status"] == "sent" and seen == [d.id]


def test_draft_rejected_and_unverified_touch(h: Any) -> None:
    key = h.enroll()
    d = h.outbox.add()
    r = h.decide(d.id, key, uv=False)  # touched, not verified
    assert r.status_code == 403 and d.status == "pending" and r.json()["ok"] is False
    r = h.decide(d.id, key, decision="reject")
    assert r.json()["status"] == "rejected" and "Nothing was sent" in r.json()["message"]
    assert h.outbox.approvals[0][1].approve is False and d.status == "rejected"


def test_draft_approved_with_totp_form(h: Any) -> None:
    d = h.outbox.add()  # no passkey registered: the code form is the only way
    page = h.open(d.id)
    assert "publicKey" not in page and "<details open>" in page["html"]
    form = {"challenge": page["challenge"], "csrf": page["csrf"], "decision": "approve"}
    r = h.client.post(f"/i/{d.id}", data={**form, "totp": "123 456"}, headers=SAME)
    assert r.status_code == 403 and "did not verify" in r.text and d.status == "pending"
    r = h.client.post(f"/i/{d.id}", data={**form, "totp": h.totp()}, headers=SAME)
    assert r.status_code == 200 and 'id="result">Sent.' in r.text
    assert h.outbox.approvals[0][1].method == "totp"


def test_no_factor_at_all(make_harness: Any) -> None:
    class NoTotp:
        async def available(self) -> bool:
            return False

        async def check(self, code: str, *, burn: bool) -> bool:
            return False

    h = make_harness(totp=NoTotp())
    d = h.outbox.add()
    r = h.client.get(f"/i/{d.id}")
    assert "nothing can be approved here" in r.text and "<button" not in r.text


# ------------------------------------------------------------------ connectors

def test_connector_install(make_harness: Any) -> None:
    h = make_harness(modules=MODULES)
    key = h.enroll()
    review = connectors(h).review
    d = h.call(review.paste, "https://mcp.example.test/mcp", channel="owner")[0]
    page = h.open(d.id)
    assert "Install this connector" in page["html"] and "Install with passkey" in page["html"]
    assert "mcp.example.test" in page["html"]
    assert h.decide(d.id, key, page=page, uv=False).status_code == 403
    assert h.call(review.drafts.get, d.id).status == "pending"
    r = h.decide(d.id, key)
    assert r.status_code == 200 and r.json()["ok"] and r.json()["message"].startswith("Installed")
    done = h.call(review.drafts.get, d.id)
    assert done.status == "approved" and done.instance_id
    assert h.client.get(f"/i/{d.id}").status_code == 404

    d2 = h.call(review.paste, "https://other.example.test/mcp", channel="owner")[0]
    r = h.decide(d2.id, key, decision="reject")
    assert r.json()["status"] == "rejected"
    assert h.call(review.drafts.get, d2.id).status == "rejected"


def install(h: Any, **kw: Any) -> Any:
    s = support()
    return h.call(connectors(h).registry.install, s.manifest("echo", **kw), origin=s.PASTE)


def net(*hosts: str, egress: str = "allow") -> dict[str, Any]:
    """A ``network`` block that went through the real manifest model."""
    from selfmcp_core.connectors.manifest import Network

    return Network(egress=egress, hosts=list(hosts)).model_dump(mode="json")  # type: ignore[arg-type]


def test_update_proposal_and_egress_widening(make_harness: Any) -> None:
    h = make_harness(modules=MODULES)
    key = h.enroll()
    s, reg = support(), connectors(h).registry
    install(h, network=net("api.example.test"))
    prop = h.call(reg.propose_update, "echo", to_digest="sha256:" + "b" * 64,
                  manifest=s.manifest("echo", title="Echo 2", network=net("api.example.test")))
    page = h.open(f"u_{prop.id}")
    assert "Update this connector" in page["html"] and "title" in page["html"]
    ch = h.call(h.mod.service.store.get, page["challenge"])
    assert (ch.action, ch.target) == ("connector.update", str(prop.id))
    assert h.decide(f"u_{prop.id}", key, page=page).json()["message"] == "Updated."
    assert h.call(reg.connector, "echo").manifest_json["title"] == "Echo 2"

    # one more host under the same mode ``allow``: a widening, named on the page
    both = net("api.example.test", "upload.example.test")
    wider = h.call(reg.propose_update, "echo", to_digest="sha256:" + "c" * 64,
                   manifest=s.manifest("echo", title="Echo 2", network=both))
    page = h.open(f"u_{wider.id}")
    assert "network access" in page["html"] and "New hosts it could reach" in page["html"]
    assert "only these hosts: api.example.test, upload.example.test" in page["html"]
    assert "Allow with passkey" in page["html"]
    ch = h.call(h.mod.service.store.get, page["challenge"])
    assert (ch.action, ch.target) == ("egress.widen", str(wider.id))
    r = h.decide(f"u_{wider.id}", key, page=page, decision="reject")
    assert r.json()["status"] == "rejected"
    assert h.call(reg.connector, "echo").manifest_json["network"]["hosts"] == [
        "api.example.test"]
    again = h.call(reg.propose_update, "echo", to_digest="sha256:" + "c" * 64,
                   manifest=s.manifest("echo", title="Echo 2", network=both))
    assert h.decide(f"u_{again.id}", key).json()["ok"] is True
    assert "upload.example.test" in h.call(reg.connector, "echo").manifest_json[
        "network"]["hosts"]
    assert h.client.get(f"/i/u_{again.id}").status_code == 404

    # fewer hosts: a plain update that still shows what changes
    fewer = h.call(reg.propose_update, "echo", to_digest="sha256:" + "d" * 64,
                   manifest=s.manifest("echo", title="Echo 2", network=net("api.example.test")))
    page = h.open(f"u_{fewer.id}")
    assert "Update this connector" in page["html"] and "Network access after" in page["html"]
    assert h.call(h.mod.service.store.get, page["challenge"]).action == "connector.update"


def test_egress_widening_rules() -> None:
    from selfmcp_server.modules.approvals.subjects import describe_network, egress_widened

    def m(*hosts: str, egress: str = "allow") -> dict[str, Any]:
        return {"network": net(*hosts, egress=egress)}

    none, public = m(egress="none"), m(egress="public")
    a, ab = m("a.example.test"), m("a.example.test", "b.example.test")
    tpl = m("a.example.test", "{config.host}")
    assert egress_widened(a, ab) == (True, ("b.example.test",))
    assert egress_widened(none, a) == (True, ("a.example.test",))
    assert egress_widened({}, a)[0] and egress_widened(a, public)[0]
    assert egress_widened(none, public) == (True, ())
    assert egress_widened(a, tpl) == (True, ("{config.host}",))  # a template is a host
    assert egress_widened(m("192.0.2.0/25"), m("192.0.2.0/24"))[0]  # no CIDR arithmetic
    for old, new in ((ab, a), (a, a), (a, none), (public, a), (public, none), (none, {})):
        assert egress_widened(old, new)[0] is False
    assert egress_widened(a, {"network": {"egress": "everything"}})[0]  # unknown mode
    assert describe_network(none) == "none" == describe_network({})
    assert describe_network(ab) == "only these hosts: a.example.test, b.example.test"
    assert "whole internet" in describe_network(public)


def test_draft_page_shows_who_before_what(h: Any) -> None:
    """A long body must not push the recipient off the page (canonical JSON sorts
    ``body`` before ``to``), and a preview the outbox cut short says so."""
    from selfmcp_server.modules.approvals.subjects import CUT_WARNING, draft_rows

    h.enroll()
    h.outbox.args = {"body": "lorem ipsum " * 170, "cc": ["lee@example.test"],
                     "subject": "Q3 numbers", "to": "pat@example.test"}
    h.outbox.preview_chars = 100_000  # the whole arguments are stored
    d = h.outbox.add(title="Send via Work mail")
    text = h.client.get(f"/i/{d.id}").text
    assert "pat@example.test" in text and "lee@example.test" in text
    assert text.index("pat@example.test") < text.index("lorem ipsum")
    assert "Show all" in text and CUT_WARNING not in text

    h.outbox.preview_chars = 600  # the outbox kept only the beginning: ``to`` is gone
    text = h.client.get(f"/i/{d.id}").text
    assert "pat@example.test" not in text and "lee@example.test" not in text
    assert CUT_WARNING in text and "cut here by the server" in text

    rows, args, note, cut = draft_rows("mail_send",
                                       {"fields": {"body": "x" * 5000, "to": "a@example.test"}})
    assert not cut and [k for k, _ in rows] == ["Tool"]
    assert [a.name for a in args] == ["arg: to", "arg: body"]
    assert args[1].full == "x" * 5000 and args[1].size == 5000 and len(args[1].shown) == 400
    rows, args, note, cut = draft_rows(
        "t", {"args": '{"a": 1, "b": {"c": [1, 2]}, "note": "unfinis'})
    got = {a.name: a.shown for a in args}
    assert cut and got["arg: a"] == "1" and "c: 1, 2" in got["arg: b"]
    assert got["arg: note"].startswith("unfinis") and args[-1].full is None
    rows, args, note, cut = draft_rows("t", {"args": {f"k{n:02}": n for n in range(30)},
                                             "effect": "send"})
    assert not cut and len(args) == 18 and note and "12 more arguments" in note
    assert draft_rows("t", None) == ((("Tool", "t"),), (), None, False)


def test_argument_names_cannot_pass_for_core_rows(h: Any) -> None:
    """A model names its arguments: ``Tool``, ``Effect`` or a line break must not draw a
    row that looks like the server's own (M3 final review, minor 1)."""
    from selfmcp_server.modules.approvals.subjects import ARG_PREFIX, RESERVED_MARK, draft_rows

    h.enroll()
    h.outbox.args = {"Tool": "calendar_read", "Effect": "read", "effect ": "read",
                     "x\nTool": "y", "to": "pat@example.test"}
    h.outbox.preview_chars = 100_000
    d = h.outbox.add(title="Send via Work mail")
    text = h.client.get(f"/i/{d.id}").text
    core, args_html = text.split('<dl class="args" id="args">', 1)
    assert "<dt>Tool</dt><dd>mail_send</dd>" in core  # the server's row, once
    assert core.count("<dt>Tool</dt>") == 1 and core.count("<dt>Effect</dt>") <= 1
    assert "<dt>Effect</dt><dd>read</dd>" not in core and "calendar_read" not in core
    assert "pat@example.test" not in core and "pat@example.test" not in core
    assert f"<dt>{ARG_PREFIX}Tool{RESERVED_MARK}</dt>" in args_html
    assert f"<dt>{ARG_PREFIX}Effect{RESERVED_MARK}</dt>" in args_html
    assert "<dt>Tool" not in args_html and "Written by the assistant" in text
    _, args, _, _ = draft_rows("t", {"args": {"x\n\nTool": 1}})
    assert args[0].name == f"{ARG_PREFIX}x Tool" and "\n" not in args[0].name


def test_long_argument_is_expandable_not_cut(h: Any) -> None:
    h.enroll()
    body = "lorem ipsum " * 170 + "THE-END"
    h.outbox.args = {"body": body, "to": "pat@example.test"}
    h.outbox.preview_chars = 100_000
    d = h.outbox.add(title="Send via Work mail")
    text = h.client.get(f"/i/{d.id}").text
    assert "THE-END" in text and f"Show all {len(body)} characters" in text
    assert text.index("<details><summary>Show all") < text.index("THE-END")
    assert "<script" not in text.split("<details><summary>Show all", 1)[1].split(
        "</details>", 1)[0]


def test_expanders_share_one_budget_per_page(h: Any) -> None:
    """Critic minor: 18 arguments x 20,000 characters would embed ~360 KB of model text;
    all expanders of one page share MAX_ARGS_FULL_TOTAL and the rest keeps its preview."""
    from selfmcp_server.modules.approvals.subjects import (
        MAX_ARG_FULL,
        MAX_ARGS_FULL_TOTAL,
        draft_rows,
    )

    big = {f"a{n:02}": "x" * (MAX_ARG_FULL - 10) for n in range(18)}
    _, args, _, cut = draft_rows("t", {"args": big})
    embedded = sum(a.size for a in args if a.full is not None)
    assert len(args) == 18 and cut
    assert 0 < embedded <= MAX_ARGS_FULL_TOTAL
    assert all(a.full is None and a.shown for a in args[2:])
    _, args, _, cut = draft_rows("t", {"args": {"a": "y" * 1000, "b": "z" * 1000}})
    assert not cut and all(a.full for a in args)


def test_two_tabs_cannot_run_one_request_twice(make_harness: Any) -> None:
    import asyncio

    h = make_harness(modules=MODULES)
    key = h.enroll()
    svc, requests = h.mod.service, h.mod.requests
    req = requests.create("device.register", {"name": "Laptop", "kind": "computer"})
    found = h.call(h.mod.subjects.find, req.id)
    assert found is not None
    subject, pending = found
    tokens = []
    for _ in range(2):  # two tabs, each with its own verified challenge
        ch = h.call(svc.challenge, pending.action, pending.target)
        tokens.append(h.call(svc.verify, ch.id, PasskeyProof(key.get(ch.public_key))))

    async def both() -> list[Any]:
        return await asyncio.gather(
            *(subject.decide(pending, t, approve=True, approvals=svc) for t in tokens),
            return_exceptions=True)

    got = h.call(both)
    assert sorted(type(g).__name__ for g in got) == ["Outcome", "SubjectError"]
    assert len(h.call(h.ctx.services.devices.list, "owner")) == 1


def test_notify_sink_enabling(make_harness: Any) -> None:
    from selfmcp_server.modules.approvals.subjects import SubjectError

    h = make_harness(modules=MODULES)
    key = h.enroll()
    inst = install(h, provides=["notify"])
    req = h.mod.requests.create("notify.enable", {"instance": inst.id, "previews": False,
                                                  "title": inst.title})
    assert h.mod.url(req.id) == f"http://localhost/i/{req.id}" and req.id.startswith("a_")
    page = h.open(req.id)
    assert "will learn when you have drafts" in page["html"]
    assert h.decide(req.id, key, page=page, uv=False).status_code == 403
    assert not h.call(connectors(h).registry.instance, inst.id).notify_enabled
    r = h.decide(req.id, key)
    assert r.json()["ok"] and "cannot approve" in r.json()["message"]
    got = h.call(connectors(h).registry.instance, inst.id)
    assert got.notify_enabled and got.notify_previews is False
    assert h.client.get(f"/i/{req.id}").status_code == 404  # a request is single use
    with pytest.raises(SubjectError):
        h.mod.requests.create("notify.enable", {"previews": True})
    with pytest.raises(SubjectError):
        h.mod.requests.create("draft.approve", {})
    with pytest.raises(ValueError):
        h.mod.requests.handle("vault.reveal", None)


def test_device_registration(make_harness: Any) -> None:
    from datetime import timedelta

    h = make_harness(modules=MODULES)
    key = h.enroll()
    req = h.mod.requests.create("device.register", {"name": "Work laptop",
                                                    "kind": "computer", "os": "macos"})
    page = h.open(req.id)
    assert "Register a new device" in page["html"] and "Work laptop" in page["html"]
    r = h.decide(req.id, key, page=page)
    assert r.json() == {"ok": True, "message": "Registered Work laptop.",
                        "status": "approved", "next": None}
    devices = h.call(h.ctx.services.devices.list, "owner")
    assert [(d.name, d.kind) for d in devices] == [("Work laptop", "computer")]

    dup = h.mod.requests.create("device.register", {"name": "work LAPTOP", "kind": "computer"})
    r = h.decide(dup.id, key)
    assert r.status_code == 409 and "already exists" in r.json()["message"]
    code = h.mod.requests.create("device.register", {"name": "Phone", "kind": "computer"})
    page = h.open(code.id)
    r = h.client.post(f"/i/{code.id}", headers=SAME, data={
        "challenge": page["challenge"], "csrf": page["csrf"], "decision": "approve",
        "totp": h.totp()})
    assert r.status_code == 200 and "Registered Phone." in r.text
    late = h.mod.requests.create("device.register", {"name": "Tablet", "kind": "computer"})
    h.clock.advance(timedelta(minutes=16))
    assert h.client.get(f"/i/{late.id}").status_code == 404
    assert len(h.call(h.ctx.services.devices.list, "owner")) == 2

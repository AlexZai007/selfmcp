"""modules/vault: the ``vault_*`` tools and the reveal flow (ARCH §6.5). The model never
gets a value from a tool call alone: the owner's factor, verified by the vault, is needed."""

import os
import uuid
from datetime import timedelta

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts import ToolProvider
from selfmcp_core.contracts.approvals import ApprovalTarget
from selfmcp_core.contracts.scopes import TOOL_SCOPES
from selfmcp_core.scrub import Scrubber
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_core.testing.m3_fakes import FakeApprovals, FakeAuthenticator, FakeVault
from selfmcp_server.app import AppContext
from selfmcp_server.modules import vault as vault_module
from selfmcp_server.modules.vault import RevealSubject, VaultProvider, VaultService
from selfmcp_server.modules.vault.provider import TOOLS
from selfmcp_server.modules.vault.settings import VaultSettings

pytestmark = [pytest.mark.m3, pytest.mark.vault]
URL = "https://hub.test"


@pytest.fixture
def clock():
    return FrozenClock()


@pytest.fixture
def auth():
    return FakeAuthenticator()


@pytest.fixture
def fake(clock, auth):
    v = FakeVault.unlocked(clock=clock)
    v.state.passkeys[auth.credential_id] = (auth.public_key, auth.label)
    return v


@pytest.fixture
def approvals(clock, auth):
    return FakeApprovals(clock=clock, passkeys=[auth])


@pytest.fixture
def scrubber():
    return Scrubber()


@pytest.fixture
def service(fake, clock, scrubber):
    return VaultService(fake, clock=clock, public_url=URL + "/", scrubber=scrubber)


@pytest.fixture
def provider(service):
    return VaultProvider(service)


@pytest.fixture
def ctx():
    return call_context(principal(label="Laptop Claude", connection_id=uuid.uuid4()))


@pytest.fixture
def secret():
    return "s3-" + os.urandom(8).hex()


@pytest.fixture
async def item(fake, secret):
    return (await fake.add_item("login", "personal", "Bank", {"user": "me",
                                                               "password": secret})).id


async def owner_approves(service, approvals, auth, request_id, **sign):
    """What the approve page does: challenge for the request's (action, target), the human
    signs, the verified token goes to the subject."""
    subject = RevealSubject(service)
    pending = await subject.load(request_id)
    ch = await approvals.challenge(pending.action, pending.target)
    token = await approvals.verify(ch.id, auth.sign(ch, **sign))
    return await subject.decide(pending, token, approve=True, approvals=approvals)


async def test_tool_definitions(provider):
    assert isinstance(provider, ToolProvider)
    tools = {t.name: t for t in await provider.list_tools()}
    assert set(tools) == {"vault_list", "vault_add", "vault_update", "vault_delete",
                          "vault_reveal", "vault_totp"}
    assert {n: TOOL_SCOPES[n] for n in tools} == {
        "vault_list": "vault:use", "vault_add": "vault:use",
        "vault_update": "vault:use", "vault_delete": "vault:use",
        "vault_reveal": "vault:reveal", "vault_totp": "vault:reveal"}
    assert tools["vault_reveal"].sensitive_output and tools["vault_totp"].sensitive_output
    assert tools["vault_add"].effect == "write"
    for t in TOOLS:
        assert t.input_schema["additionalProperties"] is False and len(t.description) < 300


async def test_list_shows_metadata_never_values(provider, ctx, item, secret):
    r = await provider.call("vault_list", {"query": "bank"}, ctx)
    text = r.content[0]["text"]
    assert item in text and "[login] Bank (fields: user, password)" in text
    assert secret not in text and secret not in str(r.structured)
    assert r.structured["vault"] == "unlocked"
    assert (await provider.call("vault_list", {"query": "nothing"}, ctx)).content[0][
        "text"].startswith("No matching")
    assert (await provider.call("vault_list", {"type": "boat"}, ctx)).structured[
        "error"] == "invalid_argument"


async def test_add_stores_a_personal_item_and_scrubs_the_value(provider, ctx, fake, scrubber,
                                                               secret):
    r = await provider.call("vault_add", {"title": "Shop", "type": "login",
                                          "fields": {"password": secret}, "tags": ["x"]}, ctx)
    assert not r.is_error and secret not in r.content[0]["text"]
    meta = (await fake.list_meta(query="shop"))[0]
    assert (meta.cls, meta.fields, r.structured["id"]) == ("personal", ("password",), meta.id)
    assert secret not in scrubber.scrub(f"args were {secret}")
    for bad in ({"fields": {}}, {"fields": {"a": 1}}, {"fields": "x"}, {"tags": "one"},
                {"type": "boat"}, {"title": " "}):
        r = await provider.call("vault_add", {"title": "T", "type": "note",
                                              "fields": {"a": "b"}, **bad}, ctx)
        assert r.is_error and r.structured["error"] == "invalid_argument"


async def test_add_binds_to_services_only_at_creation_and_args_resolve_there(
        provider, ctx, fake, secret):
    """ADR 0093: ``use_with`` binds a new item to services; a tool-argument ``$secret``
    then resolves through vaultd for those services only, other refs fall back."""
    from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound, VaultLocked
    from selfmcp_core.testing.fakes import DictSecretResolver
    from selfmcp_core.vault_secrets import VaultArgResolver

    r = await provider.call("vault_add", {"title": "Svc", "type": "token",
                                          "fields": {"value": secret},
                                          "use_with": ["fx", "u_gh"]}, ctx)
    assert not r.is_error and r.structured["use_with"] == ["u_fx", "u_gh"]
    iid = r.structured["id"]
    for bad in (["Bad Name"], "fx", [1]):
        r = await provider.call("vault_add", {"title": "T", "type": "note",
                                              "fields": {"a": "b"}, "use_with": bad}, ctx)
        assert r.is_error and r.structured["error"] == "invalid_argument"
    other = "dev-" + "x".join("abc")
    res = VaultArgResolver(fake, DictSecretResolver({"fx/token": other}),
                           scrubber=Scrubber())
    assert await res.resolve(f"{iid}/value", upstream_id="u_fx", slot="/value") == secret
    assert await res.resolve(f"{iid}#value", upstream_id="u_gh", slot="/a/b") == secret
    with pytest.raises(SecretNotAllowed):  # bound elsewhere: refused, never retried
        await res.resolve(f"{iid}/value", upstream_id="u_zz", slot="/value")
    assert await res.resolve("fx/token", upstream_id="u_fx", slot="/value") == other
    assert await res.resolve("fx/token", upstream_id="u_fx", slot="header:X") == other
    with pytest.raises(SecretNotFound):
        await VaultArgResolver(fake, None).resolve("v_nope/value", upstream_id="u_fx",
                                                   slot="/value")
    await fake.lock()
    with pytest.raises(VaultLocked):
        await res.resolve(f"{iid}/value", upstream_id="u_fx", slot="/value")


async def test_reveal_is_two_calls_with_the_owner_in_between(provider, service, approvals,
                                                             auth, ctx, item, secret, fake):
    first = await provider.call("vault_reveal", {"item": item, "field": "password"}, ctx)
    s = first.structured
    assert not first.is_error and s["status"] == "pending_approval"
    assert s["approve_url"] == f"{URL}/i/{s['request_id']}" and s["request_id"].startswith("r_")
    assert "NOT REVEALED YET" in first.content[0]["text"] and secret not in str(first)
    assert fake.state.decrypts == []
    # asking again (with or without the id) does not reveal and does not pile up requests
    again = await provider.call("vault_reveal", {"item": item, "field": "password"}, ctx)
    assert again.structured["request_id"] == s["request_id"]
    waiting = await provider.call("vault_reveal", {"item": item, "field": "password",
                                                   "request_id": s["request_id"]}, ctx)
    assert waiting.structured["status"] == "pending_approval"

    out = await owner_approves(service, approvals, auth, s["request_id"])
    assert out.ok and secret not in out.message  # the page never shows the value
    assert fake.state.decrypts == [(item, "password")]
    got = await provider.call("vault_reveal", {"item": item, "field": "password",
                                               "request_id": s["request_id"]}, ctx)
    assert got.content[0]["text"] == secret and got.structured["status"] == "revealed"
    assert secret not in str(got.structured)
    once = await provider.call("vault_reveal", {"item": item, "field": "password",
                                                "request_id": s["request_id"]}, ctx)
    assert once.is_error and secret not in str(once)  # handed out once
    assert service.requests[s["request_id"]].result is None


async def test_no_path_to_a_value_without_the_owner_factor(provider, service, approvals, auth,
                                                           ctx, item, secret, fake):
    rid = (await provider.call("vault_reveal", {"item": item, "field": "password"},
                               ctx)).structured["request_id"]
    subject = RevealSubject(service)
    pending = await subject.load(rid)
    assert (pending.action, pending.target) == ("vault.reveal", ApprovalTarget(item, "password"))
    assert ("Asked by", "Laptop Claude") in pending.summary and secret not in str(pending)

    # a token for another field / a draft / a token without the proof / an unverified touch
    other = await approvals.approve("vault.reveal", ApprovalTarget(item, "user"), auth)
    assert not (await subject.decide(pending, other, approve=True, approvals=approvals)).ok
    draft = await approvals.approve("draft.approve", item, auth)
    assert not (await subject.decide(pending, draft, approve=True, approvals=approvals)).ok
    ch = await approvals.challenge("vault.reveal", pending.target)
    token = await approvals.verify(ch.id, auth.sign(ch))
    import dataclasses

    bare = dataclasses.replace(token, proof=None)  # "approved", says the app
    assert not (await subject.decide(pending, bare, approve=True, approvals=approvals)).ok
    stranger = FakeAuthenticator()
    approvals.add_passkey(stranger)  # known to the app, never pinned in the vault
    ch2 = await approvals.challenge("vault.reveal", pending.target)
    rogue = await approvals.verify(ch2.id, stranger.sign(ch2))
    assert not (await subject.decide(pending, rogue, approve=True, approvals=approvals)).ok
    assert fake.state.decrypts == []
    r = await provider.call("vault_reveal", {"item": item, "field": "password",
                                             "request_id": rid}, ctx)
    assert r.structured["status"] == "pending_approval" and secret not in str(r)
    # the real approval still works afterwards: failed proofs did not burn the request
    assert (await subject.decide(pending, token, approve=True, approvals=approvals)).ok


async def test_value_goes_only_to_the_connection_that_asked_and_expires(
        provider, service, approvals, auth, ctx, item, secret, clock):
    rid = (await provider.call("vault_reveal", {"item": item, "field": "password"},
                               ctx)).structured["request_id"]
    await owner_approves(service, approvals, auth, rid)
    other = call_context(principal(connection_id=uuid.uuid4()))
    guest = call_context(principal(kind="guest"))
    args = {"item": item, "field": "password", "request_id": rid}
    for c, code in ((other, "not_found"), (guest, "forbidden")):
        r = await provider.call("vault_reveal", args, c)
        assert r.is_error and r.structured["error"] == code and secret not in str(r)
    r = await provider.call("vault_reveal", {**args, "field": "user"}, ctx)
    assert r.is_error and secret not in str(r)  # the id is bound to (item, field)
    clock.advance(timedelta(seconds=121))
    r = await provider.call("vault_reveal", args, ctx)
    assert r.is_error and secret not in str(r) and rid not in service.requests
    for tool in ("vault_list", "vault_add", "vault_totp"):
        assert (await provider.call(tool, {"item": item, "title": "t", "type": "note",
                                           "fields": {"a": "b"}}, guest)).structured[
            "error"] == "forbidden"


async def test_reject_and_request_expiry(provider, service, approvals, ctx, item, clock):
    rid = (await provider.call("vault_reveal", {"item": item, "field": "password"},
                               ctx)).structured["request_id"]
    subject = RevealSubject(service)
    pending = await subject.load(rid)
    out = await subject.decide(pending, None, approve=False, approvals=approvals)
    assert out.ok and out.status == "rejected"
    r = await provider.call("vault_reveal", {"item": item, "field": "password",
                                             "request_id": rid}, ctx)
    assert r.structured["error"] == "rejected"
    assert await subject.load(rid) is None and await subject.load("d_other") is None
    rid2 = (await provider.call("vault_reveal", {"item": item, "field": "password"},
                                ctx)).structured["request_id"]
    assert rid2 != rid
    clock.advance(timedelta(minutes=5))
    assert await subject.load(rid2) is None  # the page has nothing to approve any more


async def test_locked_vault_tells_the_model_to_send_the_owner_to_the_panel(
        provider, ctx, item, fake):
    await fake.lock()
    r = await provider.call("vault_reveal", {"item": item, "field": "password"}, ctx)
    text = r.content[0]["text"]
    assert r.is_error and r.structured["error"] == "vault_locked"
    assert "Open your SelfMCP panel and unlock" in text and "http" not in text  # never a link
    r = await provider.call("vault_add", {"title": "T", "type": "note",
                                          "fields": {"a": "b"}}, ctx)
    assert r.structured["error"] == "vault_locked"
    listed = await provider.call("vault_list", {}, ctx)
    assert not listed.is_error and "Vault is locked" in listed.content[0]["text"]
    fake.state.available = False
    r = await provider.call("vault_list", {}, ctx)
    assert r.structured["error"] == "vault_unavailable"


async def test_totp_tool_and_unknown_items(provider, service, approvals, auth, ctx, item,
                                           fake):
    totp = (await fake.add_item("totp", "personal", "Shop 2FA", {"seed": "seed-value"})).id
    assert (await provider.call("vault_totp", {"item": item}, ctx)).structured[
        "error"] == "not_found"  # not a TOTP item
    for args in ({"item": "v_missing", "field": "password"}, {"item": item, "field": "nope"}):
        assert (await provider.call("vault_reveal", args, ctx)).structured[
            "error"] == "not_found"
    rid = (await provider.call("vault_totp", {"item": totp}, ctx)).structured["request_id"]
    pending = await RevealSubject(service).load(rid)
    assert (pending.action, pending.target) == ("vault.totp", ApprovalTarget(totp))
    await owner_approves(service, approvals, auth, rid)
    r = await provider.call("vault_totp", {"item": totp, "request_id": rid}, ctx)
    assert r.structured["status"] == "revealed" and r.content[0]["text"][:6].isdigit()
    assert "seed-value" not in str(r)
    assert (await provider.call("vault_nope", {}, ctx)).structured["error"] == "unknown_tool"


async def test_pending_requests_are_capped(fake, clock, item):
    svc = VaultService(fake, clock=clock, settings=VaultSettings(max_pending=2))
    p = VaultProvider(svc)
    for _ in range(2):
        c = call_context(principal(connection_id=uuid.uuid4()))
        assert not (await p.call("vault_reveal", {"item": item, "field": "password"},
                                 c)).is_error
    r = await p.call("vault_reveal", {"item": item, "field": "password"},
                     call_context(principal(connection_id=uuid.uuid4())))
    assert r.structured["error"] == "rate_limited"


async def test_register_with_fakes_and_off_switch(tmp_path, monkeypatch):
    ctx = AppContext(Settings(env="test", use_fakes=True, data_dir=tmp_path,
                              public_url=URL))
    vault_module.register(ctx)
    mod = vault_module.get(ctx)
    assert mod is not None and mod.provider in ctx.services.builtin_providers
    assert mod.service.approve_url(await mod.service.request(
        principal(), "vault.reveal", (await mod.client.add_item(
            "note", "personal", "n", {"a": "b"})).id, "a")).startswith(URL + "/i/r_")
    for hook in ctx.startup:
        await hook()
    assert mod.secrets.locked is False
    monkeypatch.setenv("SELFMCP_VAULT_ENABLED", "off")
    off = AppContext(Settings(env="test", use_fakes=True, data_dir=tmp_path))
    vault_module.register(off)
    assert vault_module.get(off) is None and off.services.builtin_providers == []
    # no socket, no fakes: the module stays out of the way
    monkeypatch.setenv("SELFMCP_VAULT_ENABLED", "auto")
    monkeypatch.setenv("SELFMCP_VAULT_SOCKET", str(tmp_path / "none.sock"))
    plain = AppContext(Settings(env="test", data_dir=tmp_path))
    vault_module.register(plain)
    assert vault_module.get(plain) is None


async def test_reveal_against_the_real_daemon_with_a_real_assertion(clock):
    """Same flow, real vaultd and a real WebAuthn assertion: the daemon is the one that
    lets the value out, and only for the pinned key."""
    from selfmcp_core.contracts.approvals import TOKEN_TTL, ApprovalToken, PasskeyProof
    from selfmcp_vaultd.testing import SoftPasskey, make_engine, nonces, running_vaultd

    password, secret = "pw-" + os.urandom(8).hex(), "s3-" + os.urandom(8).hex()
    png = b"\x89PNG\r\n\x1a\n" + os.urandom(2000)
    async with running_vaultd(make_engine(clock=clock)) as (client, _eng):
        await client.init(password)
        # the nonce of every approval comes from vaultd (``approval_challenge``)
        pk, stranger = SoftPasskey(issuer=nonces(_eng)), SoftPasskey(issuer=nonces(_eng))
        await client.passkey_pin(pk.credential_id, pk.public_key, 0, "Phone", password=password)
        item = (await client.add_item("document", "personal", "Passport",
                                      {"number": secret})).id
        blob = await client.blob_put(item, png)
        service = VaultService(client, clock=clock, public_url=URL)
        provider, subject = VaultProvider(service), RevealSubject(service)
        ctx = call_context(principal(connection_id=uuid.uuid4()))
        listed = await provider.call("vault_list", {}, ctx)
        assert blob in listed.content[0]["text"] and secret not in str(listed)

        async def flow(field, key):
            rid = (await provider.call("vault_reveal", {"item": item, "field": field},
                                       ctx)).structured["request_id"]
            pending = await subject.load(rid)
            token = key.approve(pending.action, pending.target, clock=clock)
            out = await subject.decide(pending, token, approve=True, approvals=None)
            return out, await provider.call("vault_reveal", {"item": item, "field": field,
                                                             "request_id": rid}, ctx)

        out, r = await flow("number", stranger)
        assert not out.ok and r.structured["status"] == "pending_approval"
        out, r = await flow("number", pk)
        assert out.ok and r.content[0]["text"] == secret
        out, r = await flow(blob, pk)
        assert out.ok and r.content[0]["type"] == "image"
        assert r.content[0]["mimeType"] == "image/png"
        import base64

        assert base64.b64decode(r.content[0]["data"]) == png
        # a token the app made up (right shape, no human) opens nothing
        rid = (await provider.call("vault_reveal", {"item": item, "field": "number"},
                                   ctx)).structured["request_id"]
        pending = await subject.load(rid)
        now = clock.now()
        forged = ApprovalToken(challenge_id="ch_x", action="vault.reveal",
                               target=pending.target, method="passkey", nonce=os.urandom(32),
                               issued_at=now, expires_at=now + TOKEN_TTL, verified_by="vaultd",
                               proof=PasskeyProof({"id": pk.credential_id, "response": {}}))
        assert not (await subject.decide(pending, forged, approve=True, approvals=None)).ok


async def test_m2a_connector_secrets_move_into_vaultd_while_locked():
    from selfmcp_core.contracts.secrets import SecretNotAllowed
    from selfmcp_server.modules.vault.migrate import InstanceSecrets, import_connector_secrets
    from selfmcp_vaultd.testing import running_vaultd

    pw, cookie = "in-" + os.urandom(6).hex(), "out-" + os.urandom(6).hex()
    password = "pw-" + os.urandom(9).hex()
    async with running_vaultd() as (c, _eng):
        await c.init(password)
        await c.lock()
        plan = {"up_mail": InstanceSecrets(["password", "unused"], ["session"],
                                           {"password": pw, "session": cookie})}
        assert await import_connector_secrets(c, plan) == {
            "up_mail": {"password": "password", "session": "session"}}
        assert await import_connector_secrets(c, plan) == {  # again: same items, no copies
            "up_mail": {"password": "password", "session": "session"}}
        assert await c.resolve_slots("up_mail", {"password": "password",
                                                 "session": "session"}) == {
            "password": pw, "session": cookie}
        metas = await c.list_meta(upstream_id="up_mail")
        assert len(metas) == 2 and {m.cls for m in metas} == {"service"}
        with pytest.raises(SecretNotAllowed):
            await import_connector_secrets(c, {"up_x": InstanceSecrets(["a"], [], {"b": "v"})})

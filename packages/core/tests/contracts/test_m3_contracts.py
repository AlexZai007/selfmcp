"""M3 contracts: approvals, vaultd RPC schema, scopes (ADR 0040). Pure, no I/O."""

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from selfmcp_core import contracts as c
from selfmcp_core.contracts import approvals as ap
from selfmcp_core.contracts import scopes as sc
from selfmcp_core.contracts import vault as v
from selfmcp_core.testing.fakes import principal

pytestmark = pytest.mark.m3
NOW = datetime(2026, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------- approvals

def test_challenge_digest_binds_every_part():
    nonce = bytes(range(32))
    base = ap.challenge_digest("vault.reveal", ap.ApprovalTarget("v_1", "password"), nonce)
    assert len(base) == 32
    others = [
        ap.challenge_digest("vault.totp", ap.ApprovalTarget("v_1", "password"), nonce),
        ap.challenge_digest("vault.reveal", ap.ApprovalTarget("v_2", "password"), nonce),
        ap.challenge_digest("vault.reveal", ap.ApprovalTarget("v_1", "note"), nonce),
        ap.challenge_digest("vault.reveal", ap.ApprovalTarget("v_1", "password", "d_1"), nonce),
        ap.challenge_digest("vault.reveal", ap.ApprovalTarget("v_1", "password"), nonce[::-1]),
        # field boundaries cannot be shifted
        ap.challenge_digest("vault.reveal", ap.ApprovalTarget("v_1pass", "word"), nonce),
    ]
    assert len({base, *others}) == 7
    assert ap.challenge_digest("draft.approve", "d_1", nonce) == ap.challenge_digest(
        "draft.approve", ap.ApprovalTarget("d_1"), nonce)


def test_unknown_action_is_refused():
    with pytest.raises(ValueError):
        ap.challenge_digest("draft.approve_all", "d_1", b"n")


def _token(**kw):
    base = dict(challenge_id="ch_1", action="vault.reveal",
                target=ap.ApprovalTarget("v_1", "password"), method="passkey",
                nonce=b"\x01" * 32, issued_at=NOW, expires_at=NOW + ap.TOKEN_TTL,
                verified_by="vaultd", credential_id="cred",
                proof=ap.PasskeyProof({"id": "cred", "response": {"signature": "sig"}}))
    return ap.ApprovalToken(**{**base, **kw})


def test_token_covers_only_its_action_and_target():
    t = _token()
    assert t.covers("vault.reveal", ap.ApprovalTarget("v_1", "password"))
    assert not t.covers("vault.reveal", ap.ApprovalTarget("v_1", "note"))
    assert not t.covers("vault.totp", ap.ApprovalTarget("v_1", "password"))
    assert not t.covers("vault.reveal", "v_1")


def test_token_wire_round_trip_and_repr_hide_the_proof():
    t = _token()
    wire = json.loads(json.dumps(t.to_wire()))
    back = ap.ApprovalToken.from_wire(wire)
    assert (back.action, back.target, back.nonce, back.method) == (
        t.action, t.target, t.nonce, t.method)
    assert isinstance(back.proof, ap.PasskeyProof) and back.proof.credential["id"] == "cred"
    assert "sig" not in repr(t) and "sig" not in repr(t.proof)
    totp = _token(method="totp", proof=ap.TotpProof("123456"), credential_id=None)
    assert "123456" not in repr(totp)
    assert ap.ApprovalToken.from_wire(totp.to_wire()).proof == ap.TotpProof("123456")
    with pytest.raises(ValueError):
        ap.ApprovalToken.from_wire({**wire, "action": "nope"})


def test_vault_verified_actions_are_real_actions():
    assert ap.VAULT_VERIFIED_ACTIONS <= ap.ACTIONS
    assert {"draft.approve", "connector.install", "connector.update", "device.register",
            "notify.enable", "egress.widen"} <= ap.ACTIONS


def test_outbox_approval_from_token():
    t = _token(action="draft.approve", target=ap.ApprovalTarget("d_1"), proof=None,
               verified_by="app")
    a = c.Approval.from_token(t)
    assert (a.method, a.approve, a.token) == ("passkey", True, t)
    with pytest.raises(ValueError):
        c.Approval.from_token(_token())


# ---------------------------------------------------------------- vaultd schema

def test_worker_and_orchestrator_surface_is_minimal():
    worker = {n for n, m in v.RPC_METHODS.items() if m.allows("worker")}
    orch = {n for n, m in v.RPC_METHODS.items() if m.allows("orchestrator")}
    # no ``touch``: a background job must not count as owner activity (ARCH §6.3)
    assert worker == {"status", "list_meta", "resolve_slots", "seal", "unseal"}
    assert orch == {"status", "list_meta", "resolve_slots"}
    assert orch <= worker <= {n for n, m in v.RPC_METHODS.items() if m.allows("app")}
    assert {"decrypt_for_reveal", "totp_code", "unlock", "add_item", "write_output",
            "passkey_pin"} <= v.WORKER_DENIED
    with pytest.raises(v.VaultForbidden):
        v.check_role("decrypt_for_reveal", "worker")
    with pytest.raises(v.VaultInvalidParams):
        v.check_role("dump_everything", "app")


def test_methods_that_release_plaintext_need_an_approval():
    for name in ("decrypt_for_reveal", "totp_code"):
        m = v.RPC_METHODS[name]
        # ADR 0096: optional, vaultd accepts none only while ``reveal_open`` is on
        assert m.approval in ap.VAULT_VERIFIED_ACTIONS and "approval?" in m.params
        assert m.roles == {"app"}
    assert v.RPC_METHODS["passkey_pin"].approval == "passkey.add"
    # whatever changes the owner's factors, or hands a personal item to a connector
    for name in ("passkey_pin", "passkey_unpin", "prf_enroll", "totp_set", "bind_slot"):
        m = v.RPC_METHODS[name]
        assert m.approval in ap.VAULT_VERIFIED_ACTIONS and m.roles == {"app"}
        assert {"password?", "approval?"} <= set(m.params)


def test_client_protocol_covers_the_schema():
    declared = {n for n in vars(v.VaultClient) if not n.startswith("_")} - {"role"}
    # blobs are streamed by a helper WS-Vault adds on top; everything else is 1:1
    assert declared == set(v.RPC_METHODS) - {"blob_put", "blob_get"}


def test_request_checks_parameter_names():
    req = v.request("resolve_slots", {"upstream_id": "u_1", "refs": {"token": "token"}}, 7)
    assert req == {"jsonrpc": "2.0", "id": 7, "method": "resolve_slots", "v": 1,
                   "params": {"upstream_id": "u_1", "refs": {"token": "token"}}}
    with pytest.raises(v.VaultInvalidParams):
        v.request("resolve_slots", {"upstream_id": "u_1"}, 1)
    with pytest.raises(v.VaultInvalidParams):
        v.request("status", {"role": "app"}, 1)
    assert v.request("unlock", {"password": "x" * 12}, 1)["params"]


def test_errors_round_trip_without_exception_text():
    planted = "planted-" + "s3cr3t" * 3
    for code, (exc, number) in v.ERROR_CODES.items():
        resp = v.error_response(3, exc(planted))
        assert resp["error"] == {"code": number, "message": code, "data": {"code": code}}
        assert planted not in json.dumps(resp)
        assert type(v.error_from_wire(code)) is exc
    assert v.error_response(1, RuntimeError(planted))["error"]["data"]["code"] == "vault_error"
    assert type(v.error_from_wire("something_new")) is v.VaultError
    assert isinstance(v.error_from_wire("vault_locked"), c.SecretError)
    numbers = [n for _, n in v.ERROR_CODES.values()]
    assert len(numbers) == len(set(numbers))


def test_status_and_meta_shapes():
    st = v.VaultStatus("locked", locked_reason="inactivity")
    assert st.locked and not v.VaultStatus("unlocked").locked
    assert v.VaultStatus("uninitialized").locked
    names = {f.name for f in dataclasses.fields(v.VaultItemMeta)}
    assert not names & {"value", "ciphertext", "wrapped_key", "password"}
    assert v.MIN_RELOCK_S == 3600 and v.MAX_RELOCK_S == 90 * 86400
    assert timedelta(seconds=v.DEFAULT_RELOCK_S) == timedelta(days=7)
    assert timedelta(seconds=v.DEFAULT_MAX_UNLOCK_S) == timedelta(days=30)


# ---------------------------------------------------------------- scopes

N = sc.ToolNeeds


@pytest.mark.parametrize(("scopes", "needs", "ok"), [
    ({"mcp"}, N("send", sensitive_output=True, uses_secret=True), True),
    ({"tools:read"}, N("read"), True),
    ({"tools:read"}, N("write"), False),
    ({"tools"}, N("read"), True),
    ({"tools"}, N("send"), False),
    ({"tools", "send"}, N("send"), True),
    ({"tools", "send"}, N(None), True),
    ({"tools"}, N(None), False),
    ({"notes:read"}, N("read", "notes"), True),
    ({"notes:read"}, N("read", "mail"), False),
    ({"notes:write"}, N("write", "notes"), True),
    ({"notes:write"}, N("read", "notes"), True),
    ({"notes:read"}, N("write", "notes"), False),
    ({"tools:read"}, N("read", sensitive_output=True), False),
    ({"tools:read", "msg:read"}, N("read", sensitive_output=True), True),
    ({"tools"}, N("write", uses_secret=True), False),
    ({"tools", "vault:use"}, N("write", uses_secret=True), True),
    ({"tools", "send", "vault:use"}, N("send", tool="vault_reveal"), False),
    ({"tools", "send", "vault:reveal"}, N("send", tool="vault_reveal"), True),
    ({"tools:read"}, N("read", tool="events_recent"), False),
    ({"tools"}, N("write", tool="connectors_write_file"), False),
    ({"device:facts"}, N("read"), False),
    ({"admin"}, N("read"), False),
])
def test_scope_gate(scopes, needs, ok):
    assert sc.allows(scopes, needs) is ok


def test_missing_names_the_narrowest_scope():
    assert sc.missing({"tools:read"}, N("send", uses_secret=True)) == (
        "tools", "send", "vault:use")
    assert sc.missing(set(), N("read", "notes")) == ("notes:read",)
    assert sc.missing({"notes:read"}, N("write", "notes")) == ("notes:write",)
    assert sc.missing(set(), N("read", "mail")) == ("tools:read",)
    assert sc.missing({"mcp"}, N(None, sensitive_output=True, uses_secret=True)) == ()


def test_presets_and_expansion():
    assert sc.preset_of(sc.PRESETS["full"]) == "full"
    assert sc.preset_of(sc.PRESETS["read-only"]) == "read-only"
    assert sc.preset_of({"tools"}) == "custom"
    full = sc.expand(sc.PRESETS["full"])
    assert not full & {"admin", "device:facts", "git"}
    assert {"connectors:write", "msg:read", "vault:use", "vault:reveal"} <= sc.expand({"mcp"})
    assert sc.PRESETS["read-only"] == {"notes:read", "tools:read"}
    # M4 adds ``git`` (ADR 0050): a solo scope like device:facts, never in ``mcp``
    assert set(sc.GRANULAR) | {"mcp", "admin", "device:facts", "git"} == sc.ALL_SCOPES


def test_grant_rules():
    assert sc.validate_grant({"device:facts"}) == {"device:facts"}
    for bad in ({"device:facts", "tools"}, {"admin"}, {"mcp", "admin"}, {"everything"}):
        with pytest.raises(sc.ScopeError):
            sc.validate_grant(bad)


def test_guests_never_pass_and_allow_list_filters():
    guest = principal(kind="guest", scopes=frozenset({"mcp"}))
    assert not sc.principal_allows(guest, N("read"))
    assert sc.principal_missing(guest, N("read")) == ("tools:read",)
    owner = principal(scopes=frozenset({"tools:read"}))
    assert sc.principal_allows(owner, N("read")) and not sc.principal_allows(owner, N("write"))
    assert sc.upstream_allowed(owner, "u_1", "mail")
    narrow = dataclasses.replace(owner, upstream_allow=frozenset({"mail"}))
    assert sc.upstream_allowed(narrow, "u_1", "mail")
    assert not sc.upstream_allowed(narrow, "u_2", "tg")


# ---------------------------------------------------------------- carried from M2b

def test_tool_result_can_ask_for_input_without_breaking_old_callers():
    plain = c.ToolResult.text("ok")
    assert plain.input_required is None
    ask = c.ToolResult(content=[], input_required=c.InputRequest(
        mode="form", message="Which folder?", request_state="rs", schema={"type": "object"}))
    assert ask.input_required.mode == "form"
    answer = c.InputResponse("rs", "accept", {"folder": "planted-folder-name"})
    assert "planted-folder-name" not in repr(answer)
    ctx = dataclasses.fields(c.CallContext)
    assert {"can_elicit", "input_response"} <= {f.name for f in ctx}
    assert c.ToolDef("t", "d", {}).sensitive_output is False

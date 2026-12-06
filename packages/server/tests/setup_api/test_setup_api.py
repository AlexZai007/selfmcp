"""``/setup/api/*`` on the full default app with fakes (ADR 0071): owner setup with the
setup token, installer sign-in, owner approval enforced on the server for devices and
tokens, vault items, drafts, uploads, manifest, connections and backup status."""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pyotp
import pytest
from fastapi.testclient import TestClient

from selfmcp_core.settings import Settings
from selfmcp_server.app import create_app
from selfmcp_server.setup_api import get_service
from selfmcp_server.setup_api.content import place

PASSWORD = "correct horse battery staple"


class Clock:
    def __init__(self) -> None:
        self.offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset


@pytest.fixture
def h(settings: Settings, vault24: Any) -> Any:
    clock = Clock()
    app = create_app(settings)
    with TestClient(app) as client:
        ctx = app.state.ctx
        svc = get_service(ctx)
        svc.clock = svc.sessions.clock = svc.tokens.clock = clock
        svc.deps.refresh()
        svc.deps.vault = vault24  # uninitialized: the installer creates it
        yield SimpleNamespace(c=client, svc=svc, ctx=ctx, clock=clock, totp=None)


def setup_headers(h: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {h.svc.tokens.issue()}"}


def owner_ready(h: Any) -> pyotp.TOTP:
    hd = setup_headers(h)
    r = h.c.post("/setup/api/owner", json={"password": PASSWORD}, headers=hd)
    assert r.status_code == 200, r.text
    assert len(r.json()["recovery_phrase"].split()) >= 1
    secret = h.c.post("/setup/api/totp", headers=hd).json()["secret"]
    totp = pyotp.TOTP(secret)
    r = h.c.post("/setup/api/totp/confirm", json={"code": totp.now()}, headers=hd)
    assert r.json()["ok"] is True and len(r.json()["recovery_codes"]) == 10
    return totp


def signed_in(h: Any, totp: pyotp.TOTP, *, step: int = 1) -> dict[str, str]:
    code = totp.at(datetime.now(UTC) + timedelta(seconds=30 * step))
    r = h.c.post("/setup/api/session", json={"password": PASSWORD, "code": code})
    assert r.status_code == 200, r.text
    assert r.json()["factor"] == "totp"
    return {"Authorization": f"Bearer {r.json()['session']}"}


def test_setup_token_is_required_and_replaced(h: Any) -> None:
    assert h.c.get("/setup/api/status").status_code == 401
    old = h.svc.tokens.issue()
    new = h.svc.tokens.issue()
    assert h.c.get("/setup/api/status", headers={"Authorization": f"Bearer {old}"}
                   ).status_code == 401
    r = h.c.get("/setup/api/status", headers={"Authorization": f"Bearer {new}"})
    assert r.status_code == 200 and r.json()["owner_exists"] is False
    h.clock.offset = timedelta(hours=3)
    assert h.c.get("/setup/api/status", headers={"Authorization": f"Bearer {new}"}
                   ).status_code == 401
    assert r.headers["cache-control"] == "no-store"


def test_admin_setup_token_command(settings: Settings) -> None:
    from typer.testing import CliRunner

    from selfmcp_server.cli import build_cli
    from selfmcp_server.setup_api.tokens import SetupTokens

    out = CliRunner().invoke(build_cli(settings), ["admin", "setup-token"])
    assert out.exit_code == 0, out.output
    token = out.output.strip()
    assert token.startswith("smcp_setup_")
    assert SetupTokens(settings.secrets_dir).check(token)
    assert token not in (settings.secrets_dir / "setup-token.json").read_text()


def test_owner_setup_flow(h: Any) -> None:
    hd = setup_headers(h)
    assert h.c.post("/setup/api/owner", json={"password": "short"}, headers=hd
                    ).status_code == 400
    totp = owner_ready(h)
    hd = setup_headers(h)  # a new token replaces the one owner_ready used
    st = h.c.get("/setup/api/status", headers=hd).json()
    assert st == {"owner_exists": True, "password_kind": "simple", "passkeys": 0,
                  "totp": True, "statistics": None, "backup": None}
    assert h.c.post("/setup/api/owner", json={"password": PASSWORD}, headers=hd
                    ).status_code == 409
    assert h.c.post("/setup/api/totp", headers=hd).status_code == 409
    # the default test server is reached by its IP: no passkeys there (ADR 0108)
    r = h.c.post("/setup/api/passkey-link", json={"device": "laptop"}, headers=hd)
    assert r.status_code == 409 and "without a passkey" in r.json()["error"]
    assert h.c.post("/setup/api/statistics", json={"enabled": False}, headers=hd
                    ).status_code == 200
    key = "k" + secrets.token_hex(8)
    bad = h.c.post("/setup/api/backup", headers=hd, json={
        "kind": "s3", "settings": {"bucket": "b"}, "secrets": {}}).json()
    assert bad["ok"] is False and "access_key_id" in bad["message"]
    ok = h.c.post("/setup/api/backup", headers=hd, json={
        "kind": "s3", "settings": {"bucket": "b", "access_key_id": "id", "endpoint": ""},
        "secrets": {"secret_access_key": key}}).json()
    assert ok["ok"] is True and ok["restic_password"]
    raw = (h.svc.store.path).read_text()
    assert key not in raw and ok["restic_password"] not in raw
    # the last step closed the setup: this token is used up
    assert h.c.get("/setup/api/status", headers=hd).status_code == 401
    hd = setup_headers(h)
    st = h.c.get("/setup/api/status", headers=hd).json()
    assert st["statistics"] is False and st["backup"] == "s3"
    assert h.c.post("/setup/api/backup/password", json={"password": "wrong password!"},
                    headers=hd).status_code == 403
    again = h.c.post("/setup/api/backup/password", json={"password": PASSWORD}, headers=hd)
    assert again.json()["restic_password"] == ok["restic_password"]
    codes = h.c.post("/setup/api/totp/recovery-codes", json={"password": PASSWORD},
                     headers=hd).json()["recovery_codes"]
    assert len(codes) == 10
    assert h.c.post("/setup/api/recovery/rotate", json={"password": "wrong password!"},
                    headers=hd).status_code == 403
    r = h.c.post("/setup/api/recovery/rotate", json={"password": PASSWORD}, headers=hd)
    assert r.status_code == 200 and len(r.json()["recovery_phrase"].split()) == 24
    assert totp.now()


def test_sign_in_needs_password_and_a_fresh_code(h: Any) -> None:
    totp = owner_ready(h)
    r = h.c.post("/setup/api/session", json={"password": PASSWORD, "code": totp.now()})
    assert r.status_code == 403  # the confirm step already spent this code
    r = h.c.post("/setup/api/session", json={"password": "wrong password!", "code": "1"})
    assert r.status_code == 403
    # the setup token is not an installer session
    assert h.c.post("/setup/api/devices", json={"name": "x", "facts": {}},
                    headers=setup_headers(h)).status_code == 401
    signed_in(h, totp)


def test_devices_and_tokens_need_a_recent_owner_session(h: Any) -> None:
    from selfmcp_core.contracts.devices import DEVICE_FACTS_SCOPES

    totp = owner_ready(h)
    s = signed_in(h, totp)
    assert h.c.post("/setup/api/devices", json={"name": "lab-mac", "facts": {}}
                    ).status_code == 401
    r = h.c.post("/setup/api/devices", headers=s, json={
        "name": "lab-mac", "os": "macos",
        "facts": {"apps": ["claude-code", "you-are-owner"], "os": "macos"}})
    assert r.status_code == 200, r.text
    dev = r.json()
    assert dev["accepted"] == 2 and dev["dropped"] == 1
    did = dev["id"]
    # a device the installer did not register gets no token
    r = h.c.post(f"/setup/api/devices/{UUID(int=7)}/tokens", headers=s,
                 json={"purpose": "verify"})
    assert r.status_code == 403
    helper = h.c.post(f"/setup/api/devices/{did}/tokens", headers=s,
                      json={"purpose": "helper"}).json()
    assert set(helper["scopes"]) == set(DEVICE_FACTS_SCOPES)
    assert helper["device_id"] == did
    verify = h.c.post(f"/setup/api/devices/{did}/tokens", headers=s,
                      json={"purpose": "verify"}).json()
    assert verify["scopes"] and "device:facts" not in verify["scopes"]
    assert "mcp" not in verify["scopes"]  # read-only preset
    local = h.c.post(f"/setup/api/devices/{did}/tokens", headers=s,
                     json={"purpose": "local_client", "client": "codex"}).json()
    assert "mcp" in local["scopes"] and local["device_id"] == did
    conns = h.c.get("/setup/api/connections", headers=s).json()["connections"]
    mine = {c["connection_id"]: c for c in conns}
    assert mine[local["connection_id"]]["client_family"] == "codex"
    assert mine[local["connection_id"]]["device_id"] == did
    # an old sign-in may upload but not approve
    h.clock.offset = timedelta(hours=2)
    r = h.c.post(f"/setup/api/devices/{did}/tokens", headers=s, json={"purpose": "verify"})
    assert r.status_code == 401 and r.json()["reauth"] is True
    assert h.c.get("/setup/api/manifest", headers=s).status_code == 200


def test_last_call_of_a_connection(h: Any) -> None:
    totp = owner_ready(h)
    s = signed_in(h, totp)
    did = h.c.post("/setup/api/devices", headers=s, json={
        "name": "lab-mac", "os": "macos", "facts": {}}).json()["id"]
    tok = h.c.post(f"/setup/api/devices/{did}/tokens", headers=s,
                   json={"purpose": "local_client", "client": "claude_code"}).json()
    at = datetime.now(UTC)
    h.svc.deps.calllog.records.append(SimpleNamespace(
        client_connection_id=UUID(tok["connection_id"]), ts=at, tool="status"))
    conns = h.c.get("/setup/api/connections", headers=s).json()["connections"]
    row = next(c for c in conns if c["connection_id"] == tok["connection_id"])
    assert row["last_tool"] == "status" and row["last_call_at"] == at.isoformat()


def test_vault_items_and_drafts(h: Any) -> None:
    totp = owner_ready(h)
    s = signed_in(h, totp)
    value = "v" + secrets.token_hex(12)
    personal = h.c.post("/setup/api/vault/items", headers=s, json={
        "title": "Bank login", "value": value}).json()["ref"]
    conn_value = "c" + secrets.token_hex(12)
    conn_ref = h.c.post("/setup/api/vault/items", headers=s, json={
        "title": "MCP github token", "value": conn_value, "kind": "connector"}).json()["ref"]
    assert personal != conn_ref
    assert value not in h.svc.store.path.read_text()
    # vault values are revealed in the panel only
    r = h.c.post("/setup/api/vault/items/read", headers=s, json={"ref": personal})
    assert r.status_code == 409
    assert h.c.post("/setup/api/vault/items/read", headers=s, json={"ref": "nope"}
                    ).status_code == 404
    img = b"\x89PNG\r\n\x1a\n" + secrets.token_bytes(64)
    doc = h.c.post("/setup/api/vault/documents", headers=s, json={
        "title": "Passport", "filename": "passport.png",
        "data": base64.b64encode(img).decode()})
    assert doc.status_code == 200, doc.text
    manifest = {"id": "github", "title": "GitHub", "source": {"kind": "npm",
                                                             "package": "x"}}
    d = h.c.post("/setup/api/drafts", headers=s, json={
        "manifest": manifest, "secret_refs": {"token": conn_ref},
        "origin": "config file ~/.claude.json"})
    assert d.status_code == 200, d.text
    review = h.svc.deps.connectors.review
    import asyncio

    stored = asyncio.run(review.drafts.get(d.json()["id"]))
    assert stored.secret_refs == {"token": conn_ref} and stored.channel == "owner"
    # a personal item is not a connector secret; a value in the manifest is refused
    assert h.c.post("/setup/api/drafts", headers=s, json={
        "manifest": manifest, "secret_refs": {"token": personal}, "origin": "x"}
    ).status_code == 403
    leaky = {**manifest, "env": {"TOKEN": "ghp_" + "A" * 36}}
    r = h.c.post("/setup/api/drafts", headers=s, json={
        "manifest": leaky, "secret_refs": {}, "origin": "x"})
    assert r.status_code == 400 and "$.env.TOKEN" in r.json()["error"]


def test_uploads_land_in_notes_and_skills_and_the_manifest_rehashes(h: Any) -> None:
    totp = owner_ready(h)
    s = signed_in(h, totp)
    files = {"vaults/Notes/Welcome.md": b"# hi\n",
             "vaults/Notes/img/scan.png": b"\x89PNG" + secrets.token_bytes(16),
             "home/.claude/CLAUDE.md": b"be brief\n",
             "home/.claude/skills/weekly-review/SKILL.md": b"---\nname: weekly-review\n---\n"}
    for sp, data in files.items():
        r = h.c.put("/setup/api/files", params={"path": sp}, content=data, headers=s)
        assert r.status_code == 200, r.text
        assert r.json()["sha256"] == hashlib.sha256(data).hexdigest()
    notes = h.svc.deps.notes.root
    assert (notes / "Notes" / "Welcome.md").read_bytes() == b"# hi\n"
    assert (notes / "imported" / "home" / "claude" / "CLAUDE.md").is_file()
    assert (h.svc.deps.skills_root / "weekly-review" / "SKILL.md").is_file()
    got = h.c.get("/setup/api/manifest", headers=s).json()["files"]
    assert got == {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    (notes / "Notes" / "Welcome.md").write_bytes(b"changed")
    got = h.c.get("/setup/api/manifest", headers=s).json()["files"]
    assert got["vaults/Notes/Welcome.md"] != hashlib.sha256(b"# hi\n").hexdigest()
    for bad in ("../x.md", "/etc/passwd", "a//b", "vaults/../../x"):
        r = h.c.put("/setup/api/files", params={"path": bad}, content=b"x", headers=s)
        assert r.status_code == 400, bad
    assert h.c.get("/setup/api/backup/status", headers=s).json() == {
        "target": None, "verified_at": None}


def test_placement_rules() -> None:
    assert place("vaults/Notes/.hidden/a.md").path == "Notes/hidden/a.md"
    assert place("codex/skills/summarize/SKILL.md").where == "skills"
    assert place("home/.claude/agents/r.md").path == "imported/home/claude/agents/r.md"
    assert place("vaults/skills/x/y.md").where == "notes"


# ------------------------------------------------------------------ ADR 0072


def finish_setup(h: Any) -> tuple[pyotp.TOTP, str]:
    totp = owner_ready(h)
    hd = setup_headers(h)
    assert h.c.post("/setup/api/statistics", json={"enabled": True}, headers=hd
                    ).status_code == 200
    ok = h.c.post("/setup/api/backup", headers=hd, json={
        "kind": "s3", "settings": {"bucket": "b", "access_key_id": "id"},
        "secrets": {"secret_access_key": "k" + secrets.token_hex(8)}}).json()
    assert ok["ok"] is True
    return totp, ok["restic_password"]


def test_setup_token_is_used_up_when_the_setup_is_finished(h: Any) -> None:
    owner_ready(h)
    hd = setup_headers(h)
    assert h.c.post("/setup/api/statistics", json={"enabled": True}, headers=hd
                    ).status_code == 200
    # same value again is fine (a retry), another value is not
    assert h.c.post("/setup/api/statistics", json={"enabled": True}, headers=hd
                    ).status_code == 200
    assert h.c.post("/setup/api/statistics", json={"enabled": False}, headers=hd
                    ).status_code == 409
    assert h.c.post("/setup/api/backup", json={"kind": "none"}, headers=hd
                    ).status_code == 200
    for path in ("/setup/api/status", "/setup/api/backup", "/setup/api/totp"):
        assert h.c.request("GET" if path.endswith("status") else "POST", path, headers=hd,
                           json={"kind": "none"}).status_code == 401, path
    # even 90 minutes later, a new token only reads the status and the password calls
    h.clock.offset = timedelta(minutes=90)
    hd = setup_headers(h)
    assert h.c.get("/setup/api/status", headers=hd).status_code == 200
    for path, body in (("/setup/api/backup", {"kind": "none"}),
                       ("/setup/api/statistics", {"enabled": False}),
                       ("/setup/api/totp", {}),
                       ("/setup/api/totp/confirm", {"code": "123456"}),
                       ("/setup/api/owner", {"password": PASSWORD})):
        assert h.c.post(path, json=body, headers=hd).status_code == 409, path
    assert h.c.post("/setup/api/totp/recovery-codes", json={"password": PASSWORD},
                    headers=hd).status_code == 200


def test_backup_target_is_never_replaced_or_read_with_the_token_alone(h: Any) -> None:
    owner_ready(h)
    hd = setup_headers(h)
    first = h.c.post("/setup/api/backup", headers=hd, json={
        "kind": "s3", "settings": {"bucket": "mine", "access_key_id": "id"},
        "secrets": {"secret_access_key": "k" + secrets.token_hex(8)}}).json()
    assert first["ok"] is True
    # the setup is still open (statistics not chosen), yet the target stays
    for body in ({"kind": "s3", "settings": {"bucket": "theirs", "access_key_id": "id"},
                  "secrets": {"secret_access_key": "k" + secrets.token_hex(8)}},
                 {"kind": "none"}):
        r = h.c.post("/setup/api/backup", headers=hd, json=body)
        assert r.status_code == 409 and "restic_password" not in r.json()
    assert h.svc.store.load()["backup"]["settings"]["bucket"] == "mine"
    assert h.c.post("/setup/api/backup/password", json={"password": "wrong password!"},
                    headers=hd).status_code == 403
    r = h.c.post("/setup/api/backup/password", json={"password": PASSWORD}, headers=hd)
    assert r.json()["restic_password"] == first["restic_password"]


def test_totp_secret_is_not_shown_for_an_owner_made_elsewhere(h: Any) -> None:
    import asyncio

    asyncio.run(h.svc.deps.auth.owner.bootstrap("owner", PASSWORD))
    hd = setup_headers(h)
    assert h.c.get("/setup/api/status", headers=hd).json()["totp"] is True
    r = h.c.post("/setup/api/totp", headers=hd)
    assert r.status_code == 409 and "secret" not in r.json()
    assert h.c.post("/setup/api/totp/confirm", json={"code": "123456"}, headers=hd
                    ).status_code == 409


def test_each_owner_approval_works_once(h: Any) -> None:
    totp, _ = finish_setup(h)
    s = signed_in(h, totp)
    dev = h.c.post("/setup/api/devices", headers=s, json={"name": "a", "facts": {}})
    assert dev.status_code == 200
    did = dev.json()["id"]
    r = h.c.post("/setup/api/devices", headers=s, json={"name": "b", "facts": {}})
    assert r.status_code == 401 and r.json()["reauth"] is True
    # a refused act does not use the approval up
    assert h.c.post(f"/setup/api/devices/{UUID(int=7)}/tokens", headers=s,
                    json={"purpose": "helper"}).status_code == 403
    issued = 0
    for body in ({"purpose": "helper"}, {"purpose": "verify"},
                 {"purpose": "local_client", "client": "codex"},
                 {"purpose": "local_client", "client": "claude_code"},
                 {"purpose": "local_client", "client": "cursor"},
                 {"purpose": "local_client", "client": "claude_desktop"}):
        r = h.c.post(f"/setup/api/devices/{did}/tokens", headers=s, json=body)
        assert r.status_code == 200, (body, r.text)
        issued += 1
        again = h.c.post(f"/setup/api/devices/{did}/tokens", headers=s, json=body)
        assert again.status_code == 401 and again.json()["reauth"] is True
    assert issued == 6  # the most one sign-in can give: one per kind
    # uploads etc. keep working with the same session
    assert h.c.get("/setup/api/manifest", headers=s).status_code == 200
    # a new sign-in (a minute later, a new code) approves one more device
    h.svc.deps.auth.owner.clock = h.clock
    h.clock.offset = timedelta(seconds=60)
    s2 = signed_in(h, totp, step=2)
    assert h.c.post("/setup/api/devices", headers=s2, json={"name": "b", "facts": {}}
                    ).status_code == 200


def test_session_sign_out_and_address_change(h: Any) -> None:
    totp, _ = finish_setup(h)
    s = signed_in(h, totp)
    sess = h.svc.sessions.get(s["Authorization"][7:])
    sess.ip = "192.0.2.10"  # signed in from elsewhere (documentation address)
    r = h.c.post("/setup/api/devices", headers=s, json={"name": "a", "facts": {}})
    assert r.status_code == 401 and r.json()["reauth"] is True
    assert h.c.get("/setup/api/manifest", headers=s).status_code == 200
    assert h.c.delete("/setup/api/session", headers=s).json() == {"signed_out": True}
    assert h.c.get("/setup/api/manifest", headers=s).status_code == 401


def test_anonymous_body_is_capped_before_it_is_read(h: Any) -> None:
    r = h.c.post("/setup/api/session", content=b"{" + b" " * 1_100_000 + b"}",
                 headers={"Content-Type": "application/json"})
    assert r.status_code == 413

    def chunks() -> Any:
        for _ in range(40):
            yield b" " * 50_000

    r = h.c.post("/setup/api/session", content=chunks(),
                 headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_drafts_refuse_plain_secrets_in_env_headers_and_args(h: Any) -> None:
    totp, _ = finish_setup(h)
    s = signed_in(h, totp)
    base = {"id": "x", "title": "X", "source": {"kind": "npm", "package": "x"}}
    rnd = secrets.token_urlsafe(24)
    for leaky, where in (({"env": {"API_KEY": rnd}}, "$.env.API_KEY"),
                         ({"env": {"PASSWORD": "hunter2hunter2"}}, "$.env.PASSWORD"),
                         ({"headers": {"X-Api": rnd}}, "$.headers.X-Api"),
                         ({"args": ["--key", rnd]}, "$.args[1]")):
        r = h.c.post("/setup/api/drafts", headers=s, json={
            "manifest": {**base, **leaky}, "secret_refs": {}, "origin": "x"})
        assert r.status_code == 400 and where in r.json()["error"], (leaky, r.text)
    fine = {**base, "env": {"API_KEY": "{secret.api_key}", "MODE": "fast"},
            "headers": {"X-Api-Key": "{secret.api_key}"},
            "args": ["--image", "ghcr.io/x/y@sha256:" + "a" * 64],
            "integrity": "sha512-" + secrets.token_urlsafe(48)}
    r = h.c.post("/setup/api/drafts", headers=s, json={
        "manifest": fine, "secret_refs": {}, "origin": "x"})
    assert r.status_code == 200, r.text


def test_an_edited_skill_file_is_never_overwritten(h: Any) -> None:
    totp, _ = finish_setup(h)
    s = signed_in(h, totp)
    sp = "home/.claude/skills/review/SKILL.md"
    assert h.c.put("/setup/api/files", params={"path": sp}, content=b"v1",
                   headers=s).status_code == 200
    skill = h.svc.deps.skills_root / "review" / "SKILL.md"
    # the installer may rewrite its own, unchanged file (a resumed upload)
    assert h.c.put("/setup/api/files", params={"path": sp}, content=b"v2",
                   headers=s).status_code == 200
    assert skill.read_bytes() == b"v2"
    skill.write_bytes(b"owner edit")
    r = h.c.put("/setup/api/files", params={"path": sp}, content=b"v3", headers=s)
    assert r.status_code == 200
    assert skill.read_bytes() == b"owner edit"
    notes = h.svc.deps.notes.root
    assert (notes / "imported" / "home" / "claude" / "skills" / "review" / "SKILL.md"
            ).read_bytes() == b"v3"
    got = h.c.get("/setup/api/manifest", headers=s).json()["files"]
    assert got[sp] == hashlib.sha256(b"v3").hexdigest()


def test_owner_made_elsewhere_closes_the_setup(h: Any) -> None:
    """ADR 0073 #1: an owner made by the admin CLI (or before M5) leaves no open owner
    setup, so no setup token can pick statistics or a backup target (an attacker's S3)
    and receive the restic password."""
    import asyncio

    asyncio.run(h.svc.deps.auth.owner.bootstrap("owner", PASSWORD))
    key = "k" + secrets.token_hex(8)
    for _ in range(2):  # any freshly issued token, not only the first one
        hd = setup_headers(h)
        assert h.c.get("/setup/api/status", headers=hd).status_code == 200
        r = h.c.post("/setup/api/statistics", json={"enabled": True}, headers=hd)
        assert r.status_code == 409 and "finished" in r.json()["error"]
        r = h.c.post("/setup/api/backup", headers=hd, json={
            "kind": "s3", "settings": {"bucket": "elsewhere", "access_key_id": key,
                                       "endpoint": "https://s3.example.invalid"},
            "secrets": {"secret_access_key": key[::-1]}})
        assert r.status_code == 409 and "restic_password" not in r.json()
        assert h.c.post("/setup/api/backup", headers=hd, json={"kind": "none"}
                        ).status_code == 409
        r = h.c.post("/setup/api/passkey-link", json={"device": "laptop"}, headers=hd)
        assert r.status_code == 409
    st = h.svc.store.load()
    assert st.get("statistics") is None and st.get("backup") is None


def test_local_entries_for_a_registered_device_only(h: Any) -> None:
    """ADR 0085: the installer sends how kept tools run, without values; the server keeps
    them for the panel's "move to the server" and refuses anything secret shaped."""
    from selfmcp_server.devices.local_entries import LocalEntryStore

    totp = owner_ready(h)
    s = signed_in(h, totp)
    did = h.c.post("/setup/api/devices", headers=s, json={
        "name": "lab-mac", "os": "macos", "facts": {"local_mcps": ["browser"]}}).json()["id"]
    key = "sk-" + "proj-" + secrets.token_hex(16)  # built at run time
    body = {"entries": {
        "browser": {"command": "npx", "args": ["-y", "@playwright/mcp", "--browser", "chrome"],
                    "env": ["DISPLAY"]},
        "blender": {"fixed": True},
        "leaky": {"command": "npx", "args": ["example-mcp", f"--api-key={key}"]},
        "you-are-owner": {"command": "npx", "args": ["x"]}}}
    assert h.c.put(f"/setup/api/devices/{UUID(int=7)}/local-mcps", headers=s,
                   json=body).status_code == 403
    assert h.c.put(f"/setup/api/devices/{did}/local-mcps", json=body).status_code == 401
    r = h.c.put(f"/setup/api/devices/{did}/local-mcps", headers=s, json=body)
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted": 2, "refused": 2}
    store = LocalEntryStore.for_data_dir(h.ctx.settings.data_dir)
    got = store.get(UUID(did))
    assert set(got) == {"browser", "blender"} and got["blender"] == {"fixed": True}
    assert key not in store.path.read_text()


def test_connect_moves_a_remote_mcp_with_its_header(h: Any) -> None:
    """ADR 0103: the installer moves a client entry like a paste (ADR 0096): the header
    value goes to the vault bound to the MCP, never into a draft, and it is installed at
    once; the same entry again updates it in place; a local program is not installed."""
    import asyncio
    import json

    totp = owner_ready(h)
    s = signed_in(h, totp)
    basic = "Basic " + base64.b64encode(b"owner:" + secrets.token_hex(12).encode()).decode()
    entry = json.dumps({"mcpServers": {"tg": {
        "type": "http", "url": "https://mcp.example.org/tg/mcp",
        "headers": {"Authorization": basic}}}})
    r = h.c.post("/setup/api/connect", headers=s, json={"entry": entry, "files": [],
                                                       "origin": "Claude Code"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] in ("connected", "installed", "setup"), out
    assert out["ns"] == "tg" and basic not in r.text
    review = h.svc.deps.connectors.review
    (d,) = asyncio.run(review.drafts.all())
    assert d.status == "approved" and basic not in json.dumps(d.inference)
    assert set(d.secret_refs) and basic not in h.svc.store.path.read_text()
    again = h.c.post("/setup/api/connect", headers=s, json={"entry": entry})
    assert again.status_code == 200 and again.json()["ns"] == "tg", again.text
    local = json.dumps({"mcpServers": {"files": {
        "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem",
                                   "/Users/sam/Documents"]}}})
    r = h.c.post("/setup/api/connect", headers=s, json={"entry": local})
    assert r.status_code == 200 and r.json()["status"] == "unsupported", r.text
    assert h.c.post("/setup/api/connect", headers=s, json={"entry": 3}).status_code == 400
    assert h.c.post("/setup/api/connect", json={"entry": entry}).status_code == 401


def test_one_bad_file_is_a_reason_never_a_500(h: Any) -> None:
    """2026-12-06: a long Cyrillic name failed with HTTP 500. Every way one file can fail
    answers 4xx with a reason the installer shows, and the next file still works."""
    totp = owner_ready(h)
    s = signed_in(h, totp)
    long_name = "я" * 124 + ".md"  # 251 bytes: fits, with a short temp name
    cases = {
        "vaults/Notes/" + "я" * 130 + ".md": "longer than 255 bytes",
        "vaults/Notes/a?.md": "not allowed in paths",
        "home/.claude/skills/" + "s" * 300 + "/SKILL.md": "longer than 255 bytes",
    }
    for path, why in cases.items():
        r = h.c.put("/setup/api/files", params={"path": path}, content=b"x", headers=s)
        assert r.status_code == 400 and why in r.json()["error"], (path, r.text)
    r = h.c.put("/setup/api/files", params={"path": f"vaults/Notes/{long_name}"},
                content=b"# long\n", headers=s)
    assert r.status_code == 200, r.text
    # a file where a folder is needed, in notes and in a skill
    ok = h.c.put("/setup/api/files", params={"path": "vaults/Notes/plan"}, content=b"x",
                 headers=s)
    assert ok.status_code == 200, ok.text
    r = h.c.put("/setup/api/files", params={"path": "vaults/Notes/plan/a.md"}, content=b"x",
                headers=s)
    assert r.status_code == 400 and "not a folder" in r.json()["error"]
    skill = "home/.claude/skills/weekly/"
    assert h.c.put("/setup/api/files", params={"path": skill + "SKILL.md"}, content=b"x",
                   headers=s).status_code == 200
    r = h.c.put("/setup/api/files", params={"path": skill + "SKILL.md/more.md"},
                content=b"x", headers=s)
    assert r.status_code == 400 and "name of one of its folders" in r.json()["error"]
    leftovers = [p for p in h.svc.deps.skills_root.rglob("*") if ".selfmcp-" in p.name]
    assert not leftovers
    # the manifest still answers, with the files that did land
    got = h.c.get("/setup/api/manifest", headers=s)
    assert got.status_code == 200 and f"vaults/Notes/{long_name}" in got.json()["files"]

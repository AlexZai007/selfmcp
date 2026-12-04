"""``make e2e-export-import`` (PLAN M6 acceptance, ARCH §14.3, ADR 0075): Local → Cloud
fake VPS → Local, with the real app, vaultd and Postgres.

Local A: owner and vault created through the setup API (the real vaultd seals the vault
key under the password and the recovery phrase it returns), a device, a note written over
MCP. ``selfmcp export`` (stack stopped but Postgres) → archive. Cloud: a fresh fake VPS
provisioned by the installer; ``selfmcp import`` with the vault **password**; the owner,
the device, the vault ciphertext (byte for byte) and the notes with history are there;
no token, client connection or OAuth client moved; a fresh token reads the note over MCP.
Then ``selfmcp export`` on the Cloud server and ``selfmcp import`` with the **recovery
phrase** into a fresh Local B; A's token does not work on B (clients sign in again).

Needs Docker and SELFMCP_E2E_EXPORT=1 (set by the make target).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m6,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_EXPORT") != "1",
                       reason="set by `make e2e-export-import` (needs Docker)"),
]

VAULT_SQL = ("SELECT encode(sha256(coalesce(wrapped_vk, '') || coalesce(wrapped_vk_recovery, "
             "'')), 'hex') FROM vault_meta WHERE wrapped_vk IS NOT NULL")
NEVER = ("token", "client_connection", "oauth_client", "panel_session", "auth_code")


async def _mcp(url: str, token: str, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    out: list[Any] = []
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                  timeout=60) as h, \
            Client(streamable_http_client(f"{url}/mcp", http_client=h), mode="auto") as c:
        for name, args in calls:
            res = await c.call_tool("call_tool", {"name": name, "arguments": args})
            text = " ".join(getattr(b, "text", "") or "" for b in res.content)
            out.append((bool(getattr(res, "is_error", False)), text))
    return out


def _status(url: str, token: str) -> int:
    import httpx

    r = httpx.post(f"{url}/mcp", headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/json, text/event-stream"},
                   json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, timeout=20)
    return r.status_code


def _summary(out: str) -> dict[str, Any]:
    line = [ln for ln in out.splitlines() if ln.startswith("{")][-1]
    return dict(json.loads(line))


def test_local_to_cloud_and_back(tmp_path: Path) -> None:
    import harness_export as hx
    import httpx

    from selfmcp_installer.localmode.stack import pick_port

    password = "e2e-" + secrets.token_urlsafe(18)  # throwaway, this run only
    note = f"AI/e2e/move-{secrets.token_hex(4)}.md"
    body = f"moved between modes {secrets.token_hex(4)}\n"
    a = b = None
    try:
        # ---------------------------------------------------------------- Local A
        a = hx.local_stack("a", tmp_path / "home-a", pick_port(18765))
        setup = a.app("selfmcp", "admin", "setup-token").strip()
        r = httpx.post(f"{a.url}/setup/api/owner", json={"password": password},
                       headers={"Authorization": f"Bearer {setup}"}, timeout=120)
        assert r.status_code == 200, r.text[:300]
        phrase = r.json()["recovery_phrase"]
        assert len(phrase.split()) == 24
        a.app("selfmcp", "device", "add", "--name", "e2e-laptop", "--os", "macos")
        token_a = a.app("cat", "/data/secrets/local-token").strip()
        res = asyncio.run(_mcp(a.url, token_a, [("notes_write", {"path": note,
                                                                 "content": body})]))
        assert not res[0][0], res
        vault_a = a.psql(VAULT_SQL)
        head_a = a.app("git", "-C", "/data/notes", "rev-parse", "HEAD").strip()
        assert vault_a and head_a
        # the first tool call made a new key file (call log): the export refuses a stale
        # wrapped set (ADR 0080 #8), so wrap now; the vault is unlocked after setup
        a.app("selfmcp", "backup", "wrap-keys")
        a.stop_for_move()
        secrets_env = {"SELFMCP_RECOVERY_PHRASE": phrase, "SELFMCP_VAULT_PASSWORD": password,
                       "SELFMCP_EXPORT_DATABASE_URL": a.owner_db_url()}
        exp = _summary(a.cli_once("export", "--out", "/xfer/a.selfmcp", "--with-password",
                                  env=secrets_env))
        assert exp["devices"] == 1 and exp["password_slot"] is True, exp
        assert exp["server_key"] == "wrapped", exp
        archive = hx.XFER / "a.selfmcp"
        raw = archive.read_bytes()
        assert body.encode() not in raw and b"e2e-laptop" not in raw
        assert password.encode() not in raw and phrase.encode() not in raw

        # ---------------------------------------------------------------- Cloud bed
        report = hx.cloud_up()
        assert report.unavailable == [], report.to_json()
        before = {t: hx.bed_psql(f"SELECT count(*) FROM {t}") for t in NEVER}
        hx.bed_put(archive, "a.selfmcp")
        hx.bed_compose("stop app worker vaultd")
        imp = _summary(hx.bed_cli_once("import /xfer/a.selfmcp --password",
                                       env={"SELFMCP_VAULT_PASSWORD": password}))
        assert imp["from_mode"] == "local" and imp["devices"] == 1, imp
        assert imp["next"][0] == "vault_unlock"
        hx.bed_compose("up -d vaultd app", timeout=900)
        hx.bed_wait_app()
        keys = hx.bed_restore_keys({"password": password})
        assert "service_ready" in keys or "written" in keys, keys
        hx.bed_compose("up -d --wait vaultd app", timeout=900)  # vaultd ready again
        hx.bed_compose("up -d worker")
        assert hx.bed_psql("SELECT name FROM device") == "e2e-laptop"
        assert hx.bed_psql("SELECT count(*) FROM owner") == "1"
        assert hx.bed_psql(VAULT_SQL) == vault_a  # ciphertext moved as it was
        for t in NEVER:  # nothing of A's sign-ins came along; the bed's own stay
            assert hx.bed_psql(f"SELECT count(*) FROM {t}") == before[t], t
        assert hx.bed_compose("exec -T app git -C /data/notes rev-parse HEAD").strip() == head_a
        assert body.strip() in hx.bed_compose(f"exec -T app cat /data/notes/{note}")
        token_c = hx.bed.TOKEN_RE.search(hx.bed_compose(
            "exec -T app selfmcp token create --label e2e --mode compact --expires 1d"))
        assert token_c, "no token from the Cloud app"
        probe = hx.bed.run_probe(token=token_c.group(0), get_once="")
        assert (probe.get("mcp") or {}).get("tools"), probe.get("mcp")

        # ---------------------------------------------------------------- back to Local B
        # the export takes only the VK-wrapped key set and refuses a stale one (ADR 0080)
        hx.bed_compose("exec -T app selfmcp backup wrap-keys")
        hx.bed_compose("stop app worker vaultd")
        hx.bed_cli_once("export --out /xfer/c.selfmcp",
                        env={"SELFMCP_RECOVERY_PHRASE": phrase})
        back = hx.XFER / "c.selfmcp"
        hx.bed_get("c.selfmcp", back)
        b = hx.local_stack("b", tmp_path / "home-b", pick_port(18865))
        token_b = b.app("cat", "/data/secrets/local-token").strip()
        b.stop_for_move()
        imp_b = _summary(b.cli_once(
            "import", "/xfer/c.selfmcp",
            env={"SELFMCP_RECOVERY_PHRASE": phrase,
                 "SELFMCP_EXPORT_DATABASE_URL": b.owner_db_url()}))
        assert imp_b["from_mode"] == "cloud" and imp_b["moved_aside"], imp_b
        b.start({"recovery_phrase": phrase})
        assert b.psql("SELECT name FROM device") == "e2e-laptop"
        assert b.psql(VAULT_SQL) == vault_a
        assert b.app("git", "-C", "/data/notes", "rev-parse", "HEAD").strip() == head_a
        code_a, code_b = _status(b.url, token_a), _status(b.url, token_b)
        assert code_a == 401, "A's client must sign in again"
        assert code_b != 401, "B's own sign-in must survive the import"
        got = asyncio.run(_mcp(b.url, token_b, [("notes_read", {"path": note})]))
        assert not got[0][0] and body.strip() in got[0][1], got
        print(json.dumps({"export": exp, "cloud_import": imp, "local_import": imp_b,
                          "archive_sha256": hashlib.sha256(raw).hexdigest()[:16]}))
    finally:
        for s in (a, b):
            if s is not None:
                s.down()

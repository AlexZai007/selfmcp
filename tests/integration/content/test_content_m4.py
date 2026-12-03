"""WS-Content (skills, profile, files, notes git remote) on the real stack (PLAN M4
acceptance: "Obsidian Git plugin flow simulated with plain git clone/push"; "skills
applicability scenarios"): real auth with a Postgres store and the git token issued by
``selfmcp notes-git token``'s function, real devices, the real gateway with the notes
module on ``PgNoteIndex``, the files store on table ``file``, the MCP front over uvicorn.

Run: docker compose -f deploy/compose.test.yaml up -d db
     SELFMCP_TEST_DATABASE_URL=... uv run pytest tests/integration -m m4 -q
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import textwrap
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from sqlalchemy import text

from selfmcp_core.db.engine import create_engine
from selfmcp_core.settings import Settings
from selfmcp_server.app import create_app
from selfmcp_server.auth import AuthConfig, get_service
from selfmcp_server.auth import make_register as auth_register
from selfmcp_server.auth.service import AuthService
from selfmcp_server.devices import get_registry
from selfmcp_server.devices.registry import DeviceRegistryExt
from selfmcp_server.mcp_front.testing import serve
from selfmcp_server.modules.files import SqlFileIndex, get_store
from selfmcp_server.modules.notes_web.cli import issue_git_token

pytestmark = [pytest.mark.m4, pytest.mark.skills, pytest.mark.files, pytest.mark.integration,
              pytest.mark.timeout(180),
              pytest.mark.skipif(shutil.which("git") is None, reason="git CLI not installed"),
              pytest.mark.skipif(sys.platform == "win32", reason="POSIX hook (B7)")]

MODULES: list[Any] = [
    "selfmcp_server.calllog", "AUTH", "selfmcp_server.devices", "selfmcp_server.catalog",
    "selfmcp_server.tiering", "selfmcp_server.modules.outbox", "selfmcp_server.gateway",
    "selfmcp_server.modules.notes", "selfmcp_server.modules.skills",
    "selfmcp_server.modules.profile", "selfmcp_server.modules.files",
    "selfmcp_server.modules.notes_web", "selfmcp_server.mcp_front"]


def _skill(root: Path, name: str, front: str, body: str) -> None:
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\n" + textwrap.dedent(front).strip() + "\n---\n" + body,
                                encoding="utf-8")


@dataclass
class Stack:
    base: str
    app: Any
    svc: AuthService
    reg: DeviceRegistryExt
    settings: Settings
    tmp: Path

    async def mcp_token(self, device_id: Any = None) -> str:
        issued = await self.svc.create_static_token(label="cc", preset="full",
                                                    family="claude-code", device_id=device_id)
        return issued.token  # type: ignore[no-any-return]


@pytest.fixture
async def stack(db_settings: Settings, monkeypatch: pytest.MonkeyPatch,
                tmp_path: Path) -> AsyncIterator[Stack]:
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    monkeypatch.setenv("SELFMCP_NOTES_INDEX", "postgres")
    engine = create_engine(db_settings)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE device_fact, device, token, auth_code, "
                                "client_connection, oauth_client, owner, auth_event, file, "
                                "note_chunk, tool_catalog, upstream CASCADE"))
    await engine.dispose()
    skills = db_settings.data_dir / "skills"
    _skill(skills, "safari-tabs", """
        name: safari-tabs
        description: Save open Safari tabs into a note.
        requires: [safari]
        hide_when_not_applicable: true
        """, "List the tabs with browser control.\n")
    _skill(skills, "weekly-review", """
        name: weekly-review
        description: Run the weekly review.
        """, "Read Journal/ and summarize.\n")
    (db_settings.data_dir / "profile").mkdir(parents=True)
    (db_settings.data_dir / "profile" / "PROFILE.md").write_text(
        "## Summary\nIntegration owner.\n\n## More\nfull text only\n", encoding="utf-8")
    modules = [auth_register(config=AuthConfig(store="sql")) if m == "AUTH" else m
               for m in MODULES]
    app = create_app(db_settings, modules=modules)
    svc = get_service(app.state.ctx)
    reg = get_registry(svc)
    assert reg is not None
    async with serve(app) as url:
        yield Stack(url.removesuffix("/mcp"), app, svc, reg, db_settings, tmp_path)


@asynccontextmanager
async def mcp(base: str, token: str) -> AsyncIterator[Client]:
    async with (create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as http,
                Client(streamable_http_client(base + "/mcp", http_client=http), mode="auto",
                       client_info=types.Implementation(name="claude-code", version="1.0"),
                       cache=None) as c):
        yield c


async def git(cwd: Path, *args: str, env: dict[str, str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    return proc.returncode or 0, out.decode("utf-8", "replace")


def git_env(home: Path) -> dict[str, str]:
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"), "GIT_TERMINAL_PROMPT": "0",
                "GIT_AUTHOR_NAME": "Obsidian", "GIT_AUTHOR_EMAIL": "o@example.test",
                "GIT_COMMITTER_NAME": "Obsidian", "GIT_COMMITTER_EMAIL": "o@example.test"})
    return env


async def test_obsidian_git_flow_on_the_real_stack(stack: Stack) -> None:
    token, conn_id = await issue_git_token(stack.svc)
    env = git_env(stack.tmp / "home")
    remote = stack.base.replace("http://", f"http://obsidian:{token}@") + "/git/notes.git"
    vault = stack.tmp / "vault"
    code, out = await git(stack.tmp, "clone", "-q", remote, str(vault), env=env)
    assert code == 0, out
    (vault / "Journal").mkdir()
    (vault / "Journal" / "ferment.md").write_text("# Kombucha batch\n\nzymurgy notes\n",
                                                  encoding="utf-8")
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "app.json").write_text("{}\n", encoding="utf-8")
    assert (await git(vault, "add", "-A", env=env))[0] == 0
    assert (await git(vault, "commit", "-q", "-m", "vault backup", env=env))[0] == 0
    code, out = await git(vault, "push", env=env)
    assert code == 0, out

    # an AI client finds the pushed note through the real gateway + Postgres index
    mcp_token = await stack.mcp_token()
    async with mcp(stack.base, mcp_token) as c:
        r = await c.call_tool("call_tool", {"name": "notes_search",
                                            "arguments": {"query": "zymurgy"}})
        assert not r.is_error, r
        assert "Journal/ferment.md" in r.content[0].text  # type: ignore[union-attr]

    # a refused push changes nothing
    (vault / ".selfmcp").mkdir()
    (vault / ".selfmcp" / "permissions.yaml").write_text("default: {write: all}\n",
                                                          encoding="utf-8")
    await git(vault, "add", "-A", "-f", env=env)
    await git(vault, "commit", "-q", "-m", "widen", env=env)
    code, out = await git(vault, "push", env=env)
    assert code != 0 and "rejected: protected_path .selfmcp/permissions.yaml" in out
    perms = (stack.settings.notes_dir / ".selfmcp" / "permissions.yaml").read_text(
        encoding="utf-8")
    assert "write: all" not in perms.split("rules", 1)[0]

    # an MCP token is not a git token, a git token is not an MCP token (ADR 0053 #7);
    # a revoked git token stops working
    async with httpx.AsyncClient(base_url=stack.base) as h:
        r = await h.post("/mcp", headers={"Authorization": f"Bearer {token}"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "probe", "version": "1"}}})
        assert r.status_code == 401
        r = await h.get("/git/notes.git/info/refs?service=git-upload-pack",
                        headers={"Authorization": f"Bearer {mcp_token}"})
        assert r.status_code == 403
        assert await stack.svc.revoke_connection(conn_id)
        r = await h.get("/git/notes.git/info/refs?service=git-upload-pack",
                        headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401


async def test_skills_applicability_on_the_real_stack(stack: Stack) -> None:
    mac = await stack.reg.add(principal_id="owner", name="work-laptop", kind="computer",
                              os="macos", approved_by="cli")
    await stack.reg.report_facts(mac.id, {"apps": ["safari"]}, source="helper")
    box = await stack.reg.add(principal_id="owner", name="build-box", kind="computer",
                              os="linux", approved_by="cli")
    await stack.reg.report_facts(box.id, {"apps": ["chrome"]}, source="helper")

    async with mcp(stack.base, await stack.mcp_token(mac.id)) as c:
        assert [p.name for p in (await c.list_prompts()).prompts] == [
            "profile", "safari-tabs", "weekly-review"]
        res = await c.read_resource("self://profile")
        assert "full text only" in res.contents[0].text  # type: ignore[union-attr]
    async with mcp(stack.base, await stack.mcp_token(box.id)) as c:
        assert [p.name for p in (await c.list_prompts()).prompts] == ["profile",
                                                                      "weekly-review"]
        assert "- weekly-review:" in (c.instructions or "")
        assert "safari-tabs" not in (c.instructions or "")  # hidden in instructions too
        r = await c.call_tool("overview", {})
        text = r.content[0].text  # type: ignore[union-attr]
        assert 'device "build-box"' in text and "Integration owner." in text
        assert "safari-tabs" not in text
        r = await c.call_tool("get_skill", {"name": "safari-tabs"})
        assert not r.is_error
        assert r.content[0].text.startswith(  # type: ignore[union-attr]
            "This skill expects: safari. This device (build-box) is missing: safari.")


async def test_files_store_on_postgres(stack: Stack) -> None:
    fs = get_store(stack.app.state.ctx)
    assert fs is not None and isinstance(fs.index, SqlFileIndex)
    rec = await fs.put(b"<svg onload=alert(1)>", mime="image/svg+xml", name="x.svg",
                       upstream_id="u_test", call_id="c_test")
    keep = await fs.put(b"keep me", mime="text/plain", name="k.txt")
    await fs.save(keep.id)
    async with httpx.AsyncClient(base_url=stack.base) as h:
        r = await h.get(await fs.signed_url(rec.id))
        assert r.status_code == 200
        assert r.headers["content-disposition"].startswith("attachment;")
        assert r.headers["content-type"] == "application/octet-stream"
    engine = create_engine(stack.settings)
    try:
        async with engine.connect() as conn:
            row = (await conn.execute(text("SELECT path, saved, upstream_id FROM file "
                                           "WHERE id = :i"), {"i": rec.id})).one()
        assert row.path.startswith("files/") and not row.saved and row.upstream_id == "u_test"
    finally:
        await engine.dispose()
    rep = await fs.gc(stack.app.state.ctx.clock.now() + timedelta(days=31))
    assert rep.removed >= 1 and rep.kept_saved >= 1
    assert await fs.get(rec.id) is None and await fs.get(keep.id) is not None


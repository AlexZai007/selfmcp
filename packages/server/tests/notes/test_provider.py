import statistics
import time

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from selfmcp_core.contracts import ToolProvider
from selfmcp_core.testing.fakes import FakeCatalogStore, FakeDispatcher
from selfmcp_server.app import create_app
from selfmcp_server.modules.notes import NotesProvider
from selfmcp_server.modules.notes.provider import TOOLS

from .conftest import git, write_perms


@pytest.fixture
def provider(svc):
    return NotesProvider(svc)


async def test_tool_defs(provider):
    assert isinstance(provider, ToolProvider)
    tools = {t.name: t for t in await provider.list_tools()}
    assert set(tools) == {"notes_search", "notes_read", "notes_write", "notes_list",
                          "notes_move", "notes_history", "notes_revert"}
    effects = {n: t.effect for n, t in tools.items()}
    assert effects["notes_write"] == effects["notes_move"] == effects["notes_revert"] == "write"
    assert {effects[n] for n in ("notes_search", "notes_read", "notes_list",
                                 "notes_history")} == {"read"}
    for t in TOOLS:
        assert t.input_schema["type"] == "object" and len(t.description) < 300


async def test_round_trip_and_note_commit(provider, ctx, notes_root):
    r = await provider.call("notes_write", {"path": "AI/x", "content": "# T\nhello otter"}, ctx)
    assert not r.is_error
    sha = r.structured["note_commit"]
    assert sha == git(notes_root, "rev-parse", "HEAD").strip()
    assert sha[:12] in r.content[0]["text"]
    r = await provider.call("notes_search", {"query": "otter"}, ctx)
    assert r.structured["hits"][0]["path"] == "AI/x.md" and "AI/x.md" in r.content[0]["text"]
    r = await provider.call("notes_read", {"path": "AI/x.md"}, ctx)
    assert r.structured["content"] == "# T\nhello otter"
    r = await provider.call("notes_list", {}, ctx)
    assert "AI/" in r.content[0]["text"]
    r = await provider.call("notes_history", {"path": "AI/x.md"}, ctx)
    assert r.structured["commits"][0]["sha"] == sha
    r = await provider.call("notes_move", {"from": "AI/x.md", "to": "AI/y.md"}, ctx)
    assert not r.is_error and r.structured["note_commit"]
    r = await provider.call("notes_revert", {"sha": r.structured["note_commit"]}, ctx)
    assert not r.is_error and (notes_root / "AI/x.md").exists()


async def test_errors_are_is_error_results(provider, ctx):
    cases = [
        ("notes_read", {"path": "../etc/passwd"}, "invalid_path"),
        ("notes_read", {"path": "Private/x.md"}, "not_found"),
        ("notes_write", {"path": "x.md", "content": "y"}, "permission_denied"),
        ("notes_write", {"path": "AI/x.md"}, "invalid_argument"),
        ("notes_write", {"path": "AI/x.md", "content": 5}, "invalid_argument"),
        ("notes_search", {"query": "a", "limit": "many"}, "invalid_argument"),
        ("notes_nope", {}, "unknown_tool"),
    ]
    for name, args, code in cases:
        r = await provider.call(name, args, ctx)
        assert r.is_error, name
        assert r.structured["error"] == code, (name, r.structured)
        assert r.content[0]["text"].startswith(f"Error ({code})")


async def test_through_dispatch_seam(provider, ctx):
    catalog = FakeCatalogStore()
    await catalog.sync_upstream(provider.id, provider.namespace, await provider.list_tools())
    disp = FakeDispatcher(catalog, providers=[provider])
    out = await disp.dispatch("notes__notes_write",
                              {"path": "AI/d.md", "content": "via dispatcher"}, ctx)
    assert out.status == "ok" and out.result.structured["note_commit"]


def test_registers_into_app(tmp_path, settings):
    notes_dir = settings.data_dir / "notes"
    write_perms(notes_dir)
    app = create_app(settings, modules=["selfmcp_server.modules.notes"])
    ctx = app.state.ctx
    assert "selfmcp_server.modules.notes" in ctx.registered
    providers = [p for p in ctx.services.builtin_providers if p.namespace == "notes"]
    assert len(providers) == 1
    with TestClient(app):
        assert (notes_dir / ".git").is_dir()  # startup hook created the repo


def test_cli_init_creates_repo_and_default_permissions(settings, monkeypatch):
    import selfmcp_server.app as app_mod
    from selfmcp_server.cli import build_cli

    monkeypatch.setattr(app_mod, "DEFAULT_MODULES", ("selfmcp_server.modules.notes",))
    cli = build_cli(settings)
    r = CliRunner().invoke(cli, ["notes", "init"])
    assert r.exit_code == 0, r.output
    root = settings.data_dir / "notes"
    assert (root / ".git").is_dir() and (root / ".selfmcp" / "permissions.yaml").is_file()
    r = CliRunner().invoke(cli, ["notes", "reindex"])
    assert r.exit_code == 0 and "indexed 0 notes" in r.output


@pytest.mark.perf
async def test_search_p95_1000_notes_memory(svc, notes_root, ctx):
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
             "india", "juliet", "kilo", "lima", "видео", "заметка", "проект", "встреча"]
    for i in range(1000):
        folder = notes_root / f"F{i % 20}"
        folder.mkdir(exist_ok=True)
        body = "\n\n".join(
            f"## Section {j}\n" + " ".join(words[(i * 7 + j * 3 + k) % len(words)]
                                           for k in range(60)) + f" unique{i}"
            for j in range(4))
        (folder / f"note{i}.md").write_text(f"# Note {i}\n{body}\n", encoding="utf-8")
    assert await svc.reindex() == 1000
    times = []
    queries = ["alpha bravo", "видео проект", "unique500", "kilo", "заметки", "nothing here"]
    for _ in range(10):
        for q in queries:
            t0 = time.perf_counter()
            await svc.search(ctx.principal, q, limit=8)
            times.append(time.perf_counter() - t0)
    p95 = statistics.quantiles(times, n=20)[18]
    print(f"notes memory search p95 {p95 * 1000:.1f} ms")
    assert p95 < 0.1, f"p95 {p95 * 1000:.1f} ms"
    hits = (await svc.search(ctx.principal, "unique500"))["hits"]
    assert hits[0]["path"] == "F0/note500.md"

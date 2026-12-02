"""Notes against real Postgres (``note_chunk`` FTS). Needs SELFMCP_TEST_DATABASE_URL."""

import asyncio
import statistics
import time

import pytest
from sqlalchemy import text

from selfmcp_server.modules.notes import build_service
from selfmcp_server.modules.notes.index import PgNoteIndex
from selfmcp_server.modules.notes.service import NotesService
from selfmcp_server.modules.notes.settings import NotesSettings

from .conftest import write_perms

pytestmark = [pytest.mark.integration, pytest.mark.notes]


@pytest.fixture
async def pg_svc(db_engine, notes_root):
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM note_chunk"))
        await conn.execute(text("DELETE FROM settings WHERE key = 'notes.index_marker'"))
    s = NotesService(notes_root, PgNoteIndex(db_engine))
    await s.start()
    return s


async def test_write_indexes_and_search(pg_svc, db_engine, ctx):
    r = await pg_svc.write(ctx, "AI/video.md",
                           "# Видео\nГенерация видеороликов через veo-3 модель\n\n"
                           "## Images\nCreating pictures with prompts", "create")
    async with db_engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT path, chunk_no, heading, sha FROM note_chunk ORDER BY chunk_no"))).all()
    assert [(x.path, x.heading) for x in rows] == [("AI/video.md", "Видео"),
                                                   ("AI/video.md", "Images")]
    assert all(x.sha == r["note_commit"] for x in rows)
    for q in ("видеоролик", "генерации", "veo", "picture", "creating prompt", "video"):
        hits = (await pg_svc.search(ctx.principal, q))["hits"]
        assert hits and hits[0]["path"] == "AI/video.md", q
    assert (await pg_svc.search(ctx.principal, "images"))["hits"][0]["heading"] == "Images"
    assert (await pg_svc.search(ctx.principal, "giraffe"))["hits"] == []
    assert (await pg_svc.search(ctx.principal, "video", folder="Other"))["hits"] == []
    # weird query text never reaches SQL as syntax
    for q in ("'; DROP TABLE note_chunk; --", "a & | ! (", "::*", "%_\\"):
        await pg_svc.search(ctx.principal, q)


async def test_private_never_indexed_and_revert_reindexes(pg_svc, db_engine, notes_root, ctx):
    (notes_root / "Private").mkdir()
    (notes_root / "Private" / "d.md").write_text("platypus secret")
    await pg_svc.reindex()
    async with db_engine.connect() as conn:
        n = (await conn.execute(text(
            "SELECT count(*) FROM note_chunk WHERE path LIKE 'Private/%'"))).scalar()
    assert n == 0
    assert (await pg_svc.search(ctx.principal, "platypus"))["hits"] == []
    await pg_svc.write(ctx, "AI/r.md", "first wombat", "create")
    r2 = await pg_svc.write(ctx, "AI/r.md", "second koala", "replace")
    assert (await pg_svc.search(ctx.principal, "wombat"))["hits"] == []
    await pg_svc.revert(ctx, r2["note_commit"])
    assert (await pg_svc.search(ctx.principal, "wombat"))["hits"][0]["path"] == "AI/r.md"
    assert (await pg_svc.search(ctx.principal, "koala"))["hits"] == []


async def test_marker_survives_restart_and_detects_drift(pg_svc, db_engine, notes_root, ctx):
    await pg_svc.write(ctx, "AI/m.md", "marker test lemur", "create")
    s2 = NotesService(notes_root, PgNoteIndex(db_engine))
    await s2.start()
    assert s2._marker == pg_svc._marker  # no rebuild needed
    # an out-of-band commit (e.g. owner git push later) triggers a rebuild on next search
    (notes_root / "AI" / "ext.md").write_text("external gecko")
    await s2.git.run("add", "AI/ext.md")
    await s2.git.run("commit", "-qm", "external", "--author=o <o@example.invalid>")
    assert (await s2.search(ctx.principal, "gecko"))["hits"][0]["path"] == "AI/ext.md"


async def test_concurrent_writes_with_pg_index(pg_svc, notes_root, ctx):
    await asyncio.gather(*(pg_svc.write(ctx, f"AI/c{i}.md", f"parallel note number{i}",
                                        "create") for i in range(15)))
    hits = (await pg_svc.search(ctx.principal, "parallel", limit=25))["hits"]
    assert len(hits) == 15


def test_build_service_picks_pg(db_settings):
    from selfmcp_server.app import AppContext

    ctx = AppContext(db_settings)
    svc = build_service(ctx, NotesSettings())
    assert isinstance(svc.index, PgNoteIndex)


@pytest.mark.perf
async def test_search_p95_1000_notes_pg(pg_svc, notes_root, ctx):
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
             "india", "juliet", "kilo", "lima", "видео", "заметка", "проект", "встреча"]
    write_perms(notes_root)
    for i in range(1000):
        folder = notes_root / f"F{i % 20}"
        folder.mkdir(exist_ok=True)
        body = "\n\n".join(
            f"## Section {j}\n" + " ".join(words[(i * 7 + j * 3 + k) % len(words)]
                                           for k in range(60)) + f" unique{i}"
            for j in range(4))
        (folder / f"note{i}.md").write_text(f"# Note {i}\n{body}\n", encoding="utf-8")
    assert await pg_svc.reindex() == 1000
    times = []
    queries = ["alpha bravo", "видео проекты", "unique500", "kilo", "заметки", "nothing here"]
    for _ in range(10):
        for q in queries:
            t0 = time.perf_counter()
            await pg_svc.search(ctx.principal, q, limit=8)
            times.append(time.perf_counter() - t0)
    p95 = statistics.quantiles(times, n=20)[18]
    print(f"notes pg search p95 {p95 * 1000:.1f} ms")
    assert p95 < 0.1, f"p95 {p95 * 1000:.1f} ms"
    assert (await pg_svc.search(ctx.principal, "unique500"))["hits"][0]["path"] == \
        "F0/note500.md"

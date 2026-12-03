"""Files store + signed URLs + GC (ARCH §4.12; ADR 0050 #9): blobs on disk, rows in the
index, the download route's signature, disposition and header rules."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.files import (
    FILE_TTL,
    URL_TTL_MAX,
    FileNotFound,
    FileTooLarge,
    sign_url,
)
from selfmcp_core.settings import Settings
from selfmcp_server.modules.files import (
    DiskFileStore,
    MemoryFileIndex,
    clean_mime,
    clean_name,
    load_or_create_key,
)
from selfmcp_server.modules.files.routes import build_router

pytestmark = [pytest.mark.m4, pytest.mark.files]

T0 = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0)


@pytest.fixture
def store(tmp_path: Path, clock: FrozenClock) -> DiskFileStore:
    return DiskFileStore(tmp_path / "data", lambda: load_or_create_key(tmp_path / "files.key"),
                         MemoryFileIndex(), clock=clock, max_bytes=1_000_000)


@pytest.fixture
async def client(store: DiskFileStore) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(build_router(lambda: store))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://hub.example.test") as c:
        yield c


async def _chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for p in parts:
        yield p


async def test_put_get_open_round_trip(store: DiskFileStore) -> None:
    rec = await store.put(b"hello world", mime="text/plain; charset=utf-8",
                          name="../../etc/passwd", upstream_id="u_1", call_id="c_1")
    assert rec.mime == "text/plain" and rec.size == 11 and rec.name == "_.._etc_passwd"
    assert rec.expires_at == T0 + FILE_TTL and not rec.saved
    path = store.data_dir / "files" / "2026" / rec.id
    assert path.read_bytes() == b"hello world"
    assert b"".join([c async for c in store.open(rec.id)]) == b"hello world"
    assert (await store.get(rec.id)) == rec
    assert await store.get("not-an-id") is None
    with pytest.raises(FileNotFound):
        await anext(store.open("f_" + "x" * 20))


async def test_streamed_put_and_size_cap(store: DiskFileStore) -> None:
    rec = await store.put(_chunks(b"a" * 70_000, b"b" * 70_000), mime="application/pdf",
                          name="r.pdf")
    assert rec.size == 140_000
    with pytest.raises(FileTooLarge):
        await store.put(_chunks(b"x" * 600_000, b"y" * 600_000), mime="text/plain", name="big")
    leftovers = [p for p in (store.data_dir / "files").rglob("*") if p.name.endswith(".part")]
    assert leftovers == []


def test_clean_mime_and_name() -> None:
    assert clean_mime("Image/PNG") == "image/png"
    assert clean_mime("text/html\r\nX-Evil: 1") == "application/octet-stream"
    assert clean_mime("") == "application/octet-stream"
    assert clean_name('a"b<c>\n.txt') == "a_b_c__.txt"
    assert clean_name("...") == "file"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_key_file_created_once_with_0600(tmp_path: Path) -> None:
    k1 = load_or_create_key(tmp_path / "s" / "files.key")
    k2 = load_or_create_key(tmp_path / "s" / "files.key")
    assert k1 == k2 and len(k1) == 32
    assert stat.S_IMODE(os.stat(tmp_path / "s" / "files.key").st_mode) == 0o600


async def test_signed_url_served_with_safe_headers(store: DiskFileStore,
                                                   client: httpx.AsyncClient) -> None:
    rec = await store.put(b"%PDF-1.4 ...", mime="application/pdf", name="R\u00e9sum\u00e9 1.pdf")
    url = await store.signed_url(rec.id)
    r = await client.get(url)
    assert r.status_code == 200 and r.content == b"%PDF-1.4 ..."
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith('inline; filename="')
    assert "filename*=UTF-8''R%C3%A9sum%C3%A9%201.pdf" in \
        r.headers["content-disposition"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    head = await client.head(url)
    assert head.status_code == 200 and head.headers["content-length"] == str(rec.size)


@pytest.mark.parametrize("mime", ["text/html", "image/svg+xml", "application/javascript",
                                  "application/xhtml+xml"])
async def test_active_types_are_always_downloads(store: DiskFileStore, client: httpx.AsyncClient,
                                                 mime: str) -> None:
    rec = await store.put(b"<script>alert(1)</script>", mime=mime, name="x")
    url = await store.signed_url(rec.id, disposition="inline")  # asked inline, signed attachment
    assert "&d=a&" in url
    r = await client.get(url)
    assert r.headers["content-disposition"].startswith("attachment;")
    assert r.headers["content-type"] == "application/octet-stream"
    # forging d=i with the old signature fails
    r = await client.get(url.replace("&d=a&", "&d=i&"))
    assert r.status_code == 403


async def test_bad_expired_and_collected_urls(store: DiskFileStore, client: httpx.AsyncClient,
                                              clock: FrozenClock) -> None:
    rec = await store.put(b"x", mime="text/plain", name="x.txt")
    url = await store.signed_url(rec.id, ttl=timedelta(hours=1))
    q = parse_qs(urlsplit(url).query)
    tampered = url.replace(q["s"][0], q["s"][0][:-2] + ("AA" if q["s"][0][-2:] != "AA"
                                                            else "BB"))
    assert (await client.get(tampered)).status_code == 403
    assert (await client.get(f"/files/{rec.id}")).status_code == 403
    # a non-ASCII digit in e (str.isdigit() accepts it, int() does not): 403, not 500
    assert (await client.get(f"/files/{rec.id}?e=%C2%B2&d=i&s=x")).status_code == 403
    other = sign_url(b"k" * 32, rec.id, now=clock.now())  # another server's key
    assert (await client.get(other)).status_code == 403
    clock.advance(timedelta(hours=2))
    assert (await client.get(url)).status_code == 403  # expired
    # TTL is capped at 7 days whatever is asked
    long = await store.signed_url(rec.id, ttl=timedelta(days=30))
    exp = int(parse_qs(urlsplit(long).query)["e"][0])
    assert exp == int((clock.now() + URL_TTL_MAX).timestamp())
    # collected file: valid signature, 404
    clock.advance(FILE_TTL)
    fresh = await store.signed_url(rec.id)
    await store.gc(clock.now())
    assert (await client.get(fresh)).status_code == 404


async def test_gc_keeps_saved_and_fresh(store: DiskFileStore, clock: FrozenClock) -> None:
    old = await store.put(b"old" * 10, mime="text/plain", name="old")
    keep = await store.put(b"keep", mime="text/plain", name="keep")
    await store.save(keep.id)
    clock.advance(FILE_TTL + timedelta(seconds=1))
    fresh = await store.put(b"fresh", mime="text/plain", name="fresh")
    rep = await store.gc(clock.now())
    assert (rep.removed, rep.freed_bytes, rep.kept_saved) == (1, 30, 1)
    assert await store.get(old.id) is None
    assert not (store.data_dir / "files" / "2026" / old.id).exists()
    assert (await store.get(keep.id)) is not None and (await store.get(fresh.id)) is not None
    with pytest.raises(FileNotFound):
        await store.save("f_" + "z" * 20)


async def test_result_ref_shape(store: DiskFileStore) -> None:
    rec = await store.put(b"x" * 10, mime="image/png", name="p.png")
    ref = await store.result_ref(rec, "https://hub.example.test/", preview="tiny")
    assert ref["url"].startswith(f"https://hub.example.test/files/{rec.id}?e=")
    assert ref | {"url": ""} == {"url": "", "mime": "image/png", "size": 10, "name": "p.png",
                                 "preview": "tiny"}


async def test_module_registers_route_and_slot(settings: Settings) -> None:
    from selfmcp_server.app import create_app
    from selfmcp_server.modules.files import get_store

    app = create_app(settings, modules=["selfmcp_server.modules.files"])
    ctx = app.state.ctx
    fs = get_store(ctx)
    assert fs is not None and getattr(ctx.services, "files", None) is fs
    rec = await fs.put(b"abc", mime="text/plain", name="a.txt")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as c:
        r = await c.get(await fs.signed_url(rec.id))
        assert r.status_code == 200 and r.text == "abc"
    assert (settings.secrets_dir / "files.key").exists()


async def test_gc_never_drops_a_file_saved_during_the_run(store: DiskFileStore,
                                                          clock: FrozenClock) -> None:
    """Race: the owner saves a file after gc() listed it as expired. Rows are deleted first
    (unsaved only), blobs only for deleted rows, so the saved file stays servable."""
    rec = await store.put(b"late save", mime="text/plain", name="late.txt")
    clock.advance(FILE_TTL + timedelta(seconds=1))
    index = store.index
    real_expired = index.expired

    async def expired_then_save(now: Any, limit: int) -> Any:
        batch = await real_expired(now, limit)
        if batch:
            await store.save(rec.id)  # lands between listing and deleting
        return batch

    index.expired = expired_then_save  # type: ignore[method-assign]
    rep = await store.gc(clock.now())
    assert rep.removed == 0 and rep.kept_saved == 1
    got = await store.get(rec.id)
    assert got is not None and got.saved
    assert b"".join([c async for c in store.open(rec.id)]) == b"late save"

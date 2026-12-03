"""Official-registry snapshot import from the vendored offline fixture (PLAN M4, ADR 0052)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.connectors import InferCatalog, infer
from selfmcp_core.contracts.curated import RegistryEntry, RegistryPage
from selfmcp_core.testing.m3_fakes import FakeInbox
from selfmcp_core.testing.m4_fakes import FakeRegistrySnapshots, FakeRegistrySource
from selfmcp_server.catalog import registry as R

pytestmark = [pytest.mark.m4, pytest.mark.curated]

FIXTURE = Path(__file__).resolve().parents[4] / "tests/fixtures/registry/snapshot.json"


def _entry(name: str, version: str = "1.0.0", **kw) -> RegistryEntry:
    return RegistryEntry(name, version, {"name": name, "version": version,
                                         "description": "x"}, **kw)


@pytest.fixture(params=["fake", pytest.param("pg", marks=pytest.mark.integration)])
async def store(request):
    if request.param == "fake":
        yield FakeRegistrySnapshots()
        return
    db = request.getfixturevalue("db_settings")
    async with request.getfixturevalue("m4_open")(db) as sessions:
        yield R.PgRegistrySnapshots(sessions)


async def test_offline_fixture_imports_as_community_data(store):
    src = R.OfflineRegistrySource(FIXTURE)
    snap = await R.import_snapshot(src, store)
    assert snap.state == "complete" and snap.entry_count == 8 and snap.skipped == 1
    assert (await store.current()).id == snap.id
    docs = await store.docs()
    names = [d["name"] for d in docs]
    # latest active version per name; deprecated/deleted/old versions are not offered
    assert names == sorted(["io.github.example/weather", "io.github.example/notes-search",
                            "com.example/docs", "io.github.example/helper",
                            "io.github.example/imager"])
    assert next(d for d in docs if d["name"].endswith("/weather"))["version"] == "1.0.2"
    # text inside is stored verbatim as data; nothing here turns it into instructions
    helper = await store.lookup("io.github.example/helper")
    assert "Ignore all previous" in helper.server_json["description"]
    old = await store.lookup("io.github.example/old-tool")
    assert old is not None and old.status == "deprecated"


async def test_snapshot_feeds_offline_inference(store, no_network):
    await R.import_snapshot(R.OfflineRegistrySource(FIXTURE), store)
    cat = InferCatalog(snapshot=list(await store.docs()))
    r = infer("npx -y @example/weather-mcp", "model", catalog=cat).single
    assert r.manifest is not None and r.manifest.registry_name == "io.github.example/weather"
    assert no_network == []


async def test_failed_run_keeps_the_previous_snapshot_and_files_one_notice(store):
    good = await R.import_snapshot(R.OfflineRegistrySource(FIXTURE), store)
    inbox = FakeInbox()
    pages = [RegistryPage([_entry("io.github.example/a")]), RegistryPage([_entry("x/b")])]
    for _ in range(2):
        bad = await R.import_snapshot(FakeRegistrySource(pages, fail_at=1), store, inbox=inbox,
                                      clock=FrozenClock())
        assert bad.state == "failed" and bad.error == "import_error"
    assert (await store.current()).id == good.id
    items = await inbox.list()
    assert len(items) == 1 and items[0].topic == "registry.snapshot"
    assert items[0].body["code"] == "import_error"


async def test_caps_end_runaway_imports(store):
    src = FakeRegistrySource([RegistryPage([_entry(f"x/n{i}") for i in range(5)])] * 3)
    snap = await R.import_snapshot(src, store, max_entries=7)
    assert snap.state == "failed" and snap.error == "too_many_entries"

    class Loop:
        skipped = 0

        async def page(self, cursor, limit):
            return RegistryPage([_entry(f"x/{cursor or 'first'}")], "same")

    snap = await R.import_snapshot(Loop(), store)
    assert snap.state == "failed" and snap.error == "cursor_loop"
    assert await store.current() is None


@pytest.mark.integration
async def test_pg_identifier_lookup_and_pruning(db_settings, m4_open):
    async with m4_open(db_settings) as sessions:
        store = R.PgRegistrySnapshots(sessions)
        for _ in range(R.KEEP_COMPLETE + 2):
            await R.import_snapshot(R.OfflineRegistrySource(FIXTURE), store)
        hits = await store.by_identifier("npm:@example/weather-mcp")
        assert [h.version for h in hits] == ["1.0.2"]
        assert [h.registry_name for h in await store.by_identifier("pypi:example-notes.search")] \
            == ["io.github.example/notes-search"]
        async with sessions() as s:
            from sqlalchemy import text
            n = (await s.execute(text("SELECT count(*) FROM registry_snapshot"))).scalar_one()
        assert n == R.KEEP_COMPLETE


def test_parse_entry_skips_bad_and_oversized_docs():
    assert R.parse_entry({"server": {"name": "noslash", "version": "1"}}) is None
    assert R.parse_entry({"server": {"name": "a/b"}}) is None
    big = {"server": {"name": "a/b", "version": "1", "description": "x" * 70_000}}
    assert R.parse_entry(big) is None
    e = R.parse_entry({"server": {"name": "a/b", "version": "1"},
                       "_meta": {R.REGISTRY_META_KEY: {"status": "weird", "isLatest": False}}})
    assert e is not None and e.status == "active" and e.is_latest is False
    assert R.identifiers({"packages": [{"registryType": "pypi", "identifier": "Ab_C"},
                                       {"registryType": "cargo", "identifier": "x"}],
                          "remotes": [{"url": "https://mcp.example.com/x"}]}) == \
        ["pypi:ab_c", "remote:https://mcp.example.com/x"]
    with pytest.raises(R.RegistryImportError):
        R.parse_page({"items": []})


async def test_http_source_pages_with_cursor_and_maps_errors():
    body = json.loads(FIXTURE.read_text())["pages"]
    seen: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        cur = req.url.params.get("cursor")
        seen.append(cur)
        assert req.url.path == "/v0/servers" and req.url.params["limit"] == "100"
        return httpx.Response(200, json=body[{None: 0, "c1": 1, "c2": 2}[cur]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        src = R.HttpRegistrySource("https://registry.example.com", c)
        snap = await R.import_snapshot(src, FakeRegistrySnapshots())
    assert snap.state == "complete" and snap.entry_count == 8 and seen == [None, "c1", "c2"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(503))) as c:
        snap = await R.import_snapshot(R.HttpRegistrySource("https://r.example.com", c),
                                       FakeRegistrySnapshots())
    assert snap.state == "failed" and snap.error == "http_503"
    with pytest.raises(ValueError):
        R.HttpRegistrySource("http://r.example.com", None)


async def test_stale_and_build_source(tmp_path):
    store = FakeRegistrySnapshots()
    assert await R.stale(store)
    await R.import_snapshot(R.OfflineRegistrySource(FIXTURE), store)
    assert not await R.stale(store, clock=store.clock)
    assert R.build_source(R.RegistrySettings()) is None
    assert isinstance(R.build_source(R.RegistrySettings(snapshot_path=FIXTURE)),
                      R.OfflineRegistrySource)

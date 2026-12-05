"""ADR 0101: the Add MCP marketplace (registry import, popularity numbers, offline snapshot,
the page, Add into the paste flow)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from selfmcp_server.panel import market as mk

from .conftest import Env, flash_of

pytestmark = [pytest.mark.panel]
NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)


def _entry(name: str, *, pkg: dict[str, Any] | None = None, remote: str | None = None,
           desc: str = "Read and send mail", status: str = "active",
           repo: str | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {"name": name, "description": desc, "version": "1.2.0"}
    if pkg:
        doc["packages"] = [pkg]
    if remote:
        doc["remotes"] = [{"type": "streamable-http", "url": remote,
                           "headers": [{"name": "Authorization", "isSecret": True}]}]
    if repo:
        doc["repository"] = {"url": repo, "source": "github"}
    return {"server": doc, "_meta": {"io.modelcontextprotocol.registry/official": {
        "status": status, "updatedAt": "2026-11-30T02:53:33Z"}}}


NPM = {"registryType": "npm", "identifier": "@qz/mail-mcp", "version": "1.2.0",
       "environmentVariables": [{"name": "QZ_API_KEY", "isSecret": True},
                                {"name": "QZ_REGION"}]}
PAGES = {
    None: {"servers": [_entry("io.github.qz/mail", pkg=NPM,
                              repo="https://github.com/qz/mail-mcp"),
                       _entry("org.example/gone", pkg=NPM, status="deleted")],
           "metadata": {"nextCursor": "c2"}},
    "c2": {"servers": [_entry("com.example/remote", remote="https://mcp.example.org/mcp",
                              desc="Search the web"),
                       _entry("io.github.qz/fetchy", pkg={"registryType": "pypi",
                                                          "identifier": "qz-fetchy"}),
                       _entry("io.github.qz/plain", pkg={"registryType": "npm",
                                                         "identifier": "qz-plain"}),
                       _entry("x.y/no-package")],
           "metadata": {}},
}


def fake_get(calls: list[str], *, fail: bool = False) -> mk.Get:
    async def get(url: str, params: Any) -> Any:
        calls.append(url)
        if url.endswith("/v0/servers"):
            if fail:
                raise OSError("down")
            return PAGES[(params or {}).get("cursor")]
        if url.startswith(mk.NPM_DOWNLOADS):
            what = url.removeprefix(mk.NPM_DOWNLOADS)
            if what.startswith("@"):
                return {"package": what, "downloads": 5000}
            return {n: {"downloads": 70} for n in what.split(",")}
        if "pypistats" in url:
            return {"data": {"last_week": 900}}
        if "api.github.com" in url:
            return {"stargazers_count": 12}
        return None

    return get


def test_server_json_to_item_and_paste_snippet() -> None:
    it = mk.item_of(_entry("io.github.qz/mail", pkg=NPM, repo="https://github.com/qz/m"))
    assert it is not None and it.kind == "npm" and it.publisher == "qz"
    assert it.needs_key and it.keys == ("QZ_API_KEY",) and it.category == "chat"
    snippet = json.loads(it.paste())["mcpServers"]["mail"]
    assert snippet == {"command": "npx", "args": ["-y", "@qz/mail-mcp@1.2.0"],
                       "env": {"QZ_API_KEY": ""}}
    rem = mk.item_of(_entry("com.example/remote", remote="https://mcp.example.org/mcp"))
    assert rem is not None and rem.kind == "remote" and rem.needs_key
    assert json.loads(rem.paste())["mcpServers"]["remote"]["headers"] == {"Authorization": ""}
    assert mk.item_of(_entry("a.b/c", pkg=NPM, status="deprecated")) is None
    assert mk.item_of(_entry("a.b/nothing")) is None
    assert mk.item_of(_entry("a.b/c", remote="http://plain.example.org/")) is None


def test_the_paste_flow_reads_the_snippet_and_asks_for_the_key() -> None:
    from selfmcp_server.connectors.module import real_infer

    it = mk.item_of(_entry("io.github.qz/mail", pkg=NPM))
    assert it is not None
    (got,) = real_infer()(it.paste(), "owner")
    assert got.outcome == "draft" and [s.slot for s in got.secrets] == ["qz_api_key"]


async def test_build_adds_numbers_and_keeps_the_last_good_snapshot() -> None:
    calls: list[str] = []

    class Curated:
        id, source = "plain", "npm qz-plain"

    snap = await mk.build(fake_get(calls), mk.Snapshot(), [Curated()], NOW, pause=0)
    by = {i.name: i for i in snap.items}
    assert set(by) == {"io.github.qz/mail", "com.example/remote", "io.github.qz/fetchy",
                       "io.github.qz/plain"}
    assert by["io.github.qz/mail"].downloads == 5000 and by["io.github.qz/mail"].stars == 12
    assert by["io.github.qz/fetchy"].downloads == 900 and by["io.github.qz/plain"].verified
    assert snap.items[0].name == "io.github.qz/mail"  # most used first
    assert snap.sources == {"registry": "ok", "npm": "ok", "pypi": "ok", "github": "ok"}
    # a failed import never replaces a good snapshot; numbers stay
    again = await mk.build(fake_get([], fail=True), snap, [], NOW, pause=0)
    assert again.items == snap.items and again.sources["registry"] == "failed"
    # offline: the store round-trips
    store = mk.MemoryMarketStore()
    m = mk.Market(store, get=fake_get([]), clock=lambda: NOW)
    assert await m.due()
    await m.refresh(pause=0)
    assert not await m.due()
    assert [i.name for i in (await mk.Market(store).snapshot()).items] == \
        [i.name for i in snap.items]


def test_view_filters_sorts_and_counts() -> None:
    items = [mk.MarketItem("a/1", "Mail", "send mail", "a", "npm", "m", "1", "2026-11-01", "",
                           False, (), "chat", downloads=10),
             mk.MarketItem("a/2", "Pg", "postgres sql", "a", "npm", "p", "1", "2026-12-01", "",
                           True, ("K",), "data", stars=3)]
    v = mk.view(mk.Snapshot("x", items))
    assert v["counts"]["chat"] == 1 and len(v["popular"]) == 2 and v["all"] == 2
    assert [i.name for i in mk.view(mk.Snapshot("x", items), cat="data")["rows"]] == ["a/2"]
    assert [i.name for i in mk.view(mk.Snapshot("x", items), q="MAIL")["rows"]] == ["a/1"]
    assert mk.view(mk.Snapshot("x", items), sort="recent")["rows"][0].name == "a/2"


async def test_add_page_shows_the_marketplace_and_add_goes_to_review(owner: Env) -> None:
    snap = await mk.build(fake_get([]), mk.Snapshot(), [], NOW, pause=0)
    owner.deps.market = mk.Market(mk.MemoryMarketStore(snap))
    text = (await owner.get("/panel/mcp/add")).text
    for token in ("Marketplace", "Popular", "needs a key", "Community", "5k", "/week",
                  'href="/panel/mcp/add?cat=chat', "Messaging"):
        assert token in text, token
    assert "Refresh now" not in text  # no import here: nothing to refresh
    text = (await owner.get("/panel/mcp/add?cat=search")).text
    assert "mcp.example.org" in text and "@qz/mail-mcp" not in text.split("All servers")[1]
    assert flash_of(await owner.post("/panel/mcp/add/refresh")) == "market_off"
    it = next(i for i in snap.items if i.kind == "npm" and i.needs_key)
    r = await owner.post("/panel/connect/paste", {"text": it.paste()})
    assert r.status_code in (200, 303)
    owner.deps.market = None
    assert "Marketplace" in (await owner.get("/panel/mcp/add")).text

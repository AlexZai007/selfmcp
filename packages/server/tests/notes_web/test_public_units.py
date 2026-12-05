"""ADR 0097 units: public link store, link resolution for the graph, public rendering."""

from __future__ import annotations

import json
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from selfmcp_server.modules.notes_web.graph import Resolver, build_graph
from selfmcp_server.modules.notes_web.public import PublicLinks
from selfmcp_server.modules.notes_web.render import render

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def test_store_keeps_only_the_hash_and_states(tmp_path: Path) -> None:
    now = [T0]
    st = PublicLinks(tmp_path / "links.json", clock=lambda: now[0])
    link, token = st.create("A/x.md", days=2)
    raw = (tmp_path / "links.json").read_text()
    assert token not in raw and json.loads(raw)["links"][0]["token_hash"] == link.token_hash
    if sys.platform != "win32":
        assert stat.S_IMODE((tmp_path / "links.json").stat().st_mode) == 0o600
    assert st.resolve(token) == link
    assert st.resolve(token[:-1] + ("A" if token[-1] != "A" else "B")) is None
    assert st.resolve("not a token") is None
    assert [x.id for x in st.covering("A/x.md")] == [link.id]
    folder, _ = st.create("A/", days=None)
    assert {x.id for x in st.covering("A/x.md")} == {link.id, folder.id}
    assert st.covering("AB/x.md") == []
    now[0] = T0 + timedelta(days=3)
    assert st.resolve(token) is None and link.state(now[0]) == "expired"
    assert st.revoke(folder.id) and not st.revoke(folder.id)
    assert {x.id: x.state(now[0]) for x in st.all()} == {link.id: "expired",
                                                          folder.id: "revoked"}
    for bad in (0, 366):
        with pytest.raises(ValueError):
            st.create("A/x.md", days=bad)


def test_broken_store_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "links.json").write_text("{not json")
    st = PublicLinks(tmp_path / "links.json")
    assert st.all() == [] and st.resolve("A" * 43) is None


def test_resolver_like_obsidian() -> None:
    r = Resolver(["Deep/x/Plan.md", "Plan.md", "Work/notes.md", "Work/sub/a.md"])
    assert r.wiki("plan") == "Plan.md"  # the shortest path wins
    assert r.wiki("Deep/x/Plan") == "Deep/x/Plan.md"
    assert r.wiki("nope") is None
    assert r.relative("Work/notes.md", "sub/a.md") == "Work/sub/a.md"
    assert r.relative("Work/sub/a.md", "../notes.md#top") == "Work/notes.md"
    assert r.relative("Work/notes.md", "../../etc/passwd") is None
    assert r.relative("Work/notes.md", "https://example.org/a.md") is None
    assert r.links("Work/notes.md", "[[Plan]] [s](sub/a.md) ![i](sub/a.md) [[Work/notes]]") \
        == {"Plan.md", "Work/sub/a.md"}


def test_graph_caps_and_groups() -> None:
    notes = [(f"F{i % 3}/n{i}.md", f"[[n{i + 1}]]") for i in range(10)]
    g = build_graph(notes)
    assert len(g["nodes"]) == 10 and len(g["links"]) == 9
    assert {n["group"] for n in g["nodes"]} == {0, 1, 2}
    assert build_graph(notes, keep=lambda p: p.startswith("F0/"))["links"] == []


def test_public_render_drops_images_and_unshared_links() -> None:
    html = render("![a](x.png) [[in]] [[out]] [w](https://example.org) <b onclick=x>b</b>",
                  rewrite=lambda t: "/p/T/in.md" if "in.md" in t else None)
    assert "<img" not in html and 'href="/p/T/in.md"' in html
    assert '<span class="unshared">out</span>' in html
    assert 'href="https://example.org"' in html and "<b onclick" not in html

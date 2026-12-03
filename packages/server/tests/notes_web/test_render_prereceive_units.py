"""Units: Markdown sanitizing, wikilinks/backlinks, pre-receive path rules, hook script."""

from __future__ import annotations

from html.parser import HTMLParser

import pytest

from selfmcp_server.modules.notes_web.git_remote import hook_script, token_from
from selfmcp_server.modules.notes_web.hook import parse
from selfmcp_server.modules.notes_web.prereceive import check_path
from selfmcp_server.modules.notes_web.render import is_backlink, links_of, render

pytestmark = [pytest.mark.m4, pytest.mark.files]

XSS = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "[a](javascript:alert(1))",
    "[a](JaVaScRiPt:alert(1))",
    "[a](data:text/html;base64,PHNjcmlwdD4=)",
    "![i](javascript:alert(1))",
    "<a href=\"javascript:alert(1)\">x</a>",
    "<iframe src=\"https://example.test\"></iframe>",
    "<style>body{display:none}</style>",
    "<svg onload=alert(1)>",
    "[[x\" onmouseover=\"alert(1)]]",
    "<details open ontoggle=alert(1)>",
    "[a](vbscript:msgbox)",
]


ALLOWED_TAGS = {"p", "a", "img", "strong", "em", "code", "pre", "ul", "li", "h1"}


class Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[str, list[tuple[str, str | None]]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.seen.append((tag, attrs))


@pytest.mark.parametrize("src", XSS)
def test_render_never_emits_active_markup(src: str) -> None:
    p = Tags()
    p.feed(render(src))
    for tag, attrs in p.seen:
        assert tag in ALLOWED_TAGS, (src, tag)
        for name, value in attrs:
            assert not name.startswith("on"), (src, name)
            if name in ("href", "src"):
                v = (value or "").strip().lower()
                assert not v.startswith(("javascript:", "data:", "vbscript:")), (src, v)


def test_render_keeps_markdown_and_safe_links() -> None:
    html = render("# T\n\n*i* **b** ~~s~~ `c`\n\n- [web](https://example.test)\n"
                  "- [rel](Notes/a.md)\n- [[Inbox/x|label]]\n\n```\n[[not a link]]\n```\n")
    assert "<h1>T</h1>" in html and "<em>i</em>" in html and "<s>s</s>" in html
    assert 'href="https://example.test"' in html and 'rel="noopener noreferrer"' in html
    assert 'href="Notes/a.md"' in html
    assert 'href="/notes/view/Inbox/x.md" rel="noopener noreferrer">label</a>' in html
    assert "[[not a link]]" in html  # code is left alone


def test_front_matter_not_rendered_as_body() -> None:
    assert "applies_to" not in render("---\napplies_to: [os:macos]\n---\nbody\n")


def test_links_and_backlinks() -> None:
    text = "see [[plan]], [[AI/plan|x]] and [y](Journal/day.md) and [z](https://e.test/a.md)"
    assert links_of(text) == {"plan.md", "AI/plan.md", "Journal/day.md"}
    assert is_backlink(text, "AI/plan.md") and is_backlink(text, "Other/plan.md")
    assert not is_backlink(text, "AI/other.md")


@pytest.mark.parametrize(("path", "code"), [
    ("Notes/a.md", None),
    (".obsidian/app.json", None),
    (".obsidian/plugins/obsidian-git/main.js", None),
    ("\u00dcberblick/notiz.md", None),
    (".selfmcp/permissions.yaml", "protected_path"),
    (".gitmodules", "protected_path"),
    (".gitattributes", "protected_path"),
    (".gitignore", "protected_path"),
    ("a/.gitignore", "protected_path"),
    (".obsidian/.hot", "bad_path"),
    (".trash/x.md", "bad_path"),
    ("a/../b.md", "bad_path"),
    ("a/b:c.md", "bad_path"),
    ("a/COM1.md", "bad_path"),
    ("a/trailing .md", None),
    ("a/x\x01.md", "bad_path"),
    ("a/ b.md", None),
])
def test_check_path(path: str, code: str | None) -> None:
    got = check_path(path)
    assert (got.code if got else None) == code


def test_hook_parse_and_script() -> None:
    ups = parse("0" * 40 + " " + "a" * 40 + " refs/heads/main\ngarbage\n")
    assert len(ups) == 1 and ups[0].is_create and ups[0].ref == "refs/heads/main"
    script = hook_script("/opt/py env/bin/python")
    assert script.startswith("#!/bin/sh\n")
    assert "'/opt/py env/bin/python' -m selfmcp_server.modules.notes_web.hook" in script


def test_token_from_headers() -> None:
    import base64

    from starlette.requests import Request

    def req(value: str) -> Request:
        return Request({"type": "http", "headers": [(b"authorization", value.encode())]})

    secret = "-".join(["t", "x"])
    assert token_from(req(f"Bearer {secret}")) == secret
    assert token_from(req("Basic " + base64.b64encode(f"u:{secret}".encode()).decode())) \
        == secret
    assert token_from(req("Basic " + base64.b64encode(b"nouser").decode())) is None
    assert token_from(req("Basic !!!")) is None
    assert token_from(req("Digest x")) is None

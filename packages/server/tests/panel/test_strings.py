"""PLAN M3 acceptance: "panel screens render with en strings only". Three checks: no
template carries wording of its own, every key in use exists, and every rendered screen
is made of table strings plus marked data."""

from __future__ import annotations

import re
import tomllib
from html.parser import HTMLParser
from pathlib import Path

import pytest

import selfmcp_server.panel as panel_pkg
from selfmcp_server.panel.i18n import MissingString, Strings, load_strings

pytestmark = [pytest.mark.m3, pytest.mark.panel]

ROOT = Path(panel_pkg.__file__).parent
TEMPLATES = sorted((ROOT / "templates").glob("*.html"))
VISIBLE_ATTRS = {"title", "placeholder", "alt", "aria-label", "data-confirm", "data-ok",
                 "data-failed", "label"}
DATA_TAGS = {"code", "time", "pre", "script", "style"}
VOID = {"meta", "link", "input", "br", "hr", "img"}
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
_LETTER = re.compile(r"[^\W\d_]")
_MARK = re.compile(r"⟦[^⟧]*⟧")


class Visible(HTMLParser):
    """Collects text a person can read that is not marked as data."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[bool] = []  # True = inside a data element
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = dict(attrs)
        for k, v in attrs:
            if k in VISIBLE_ATTRS and v:
                self.found.append(v)
        if tag == "input" and names.get("type") in ("submit", "button") and names.get("value"):
            self.found.append(str(names["value"]))
        if tag in VOID:
            return
        inside = bool(self.stack and self.stack[-1])
        self.stack.append(inside or "data-v" in names or tag in DATA_TAGS)

    def handle_endtag(self, tag: str) -> None:
        if tag not in VOID and self.stack:
            self.stack.pop()

    def handle_data(self, data: str) -> None:
        if not (self.stack and self.stack[-1]):
            self.found.append(data)


def visible(html: str) -> list[str]:
    p = Visible()
    p.feed(html)
    return [s.strip() for s in p.found if s.strip()]


def marker_strings() -> Strings:
    """A table where every string is its own key in brackets."""
    real = load_strings("en")
    s = Strings({})
    s.flat = {k: f"⟦{k}⟧" for k in real.flat}
    return s


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_templates_hold_no_wording(path: Path) -> None:
    source = _JINJA.sub(" ", path.read_text(encoding="utf-8"))
    bad = [s for s in visible(source) if _LETTER.search(s)]
    assert not bad, f"{path.name}: literal text outside t(): {bad}"


def test_static_script_holds_no_wording() -> None:
    js = (ROOT / "static" / "panel.js").read_text(encoding="utf-8")
    assert "textContent = form.dataset" in js and "alert(" not in js
    # the only strings assigned to the page come from data attributes
    assert not re.search(r'textContent\s*=\s*["\']', js)


def test_every_key_in_use_exists_and_table_is_english() -> None:
    table = load_strings("en")
    assert table.lang == "en" and [p.name for p in (ROOT / "strings").iterdir()] == ["en.toml"]
    used: set[str] = set()
    groups: set[str] = set()
    plural: set[str] = set()
    sources = TEMPLATES + sorted(ROOT.rglob("*.py"))
    for path in sources:
        text = path.read_text(encoding="utf-8")
        used |= set(re.findall(r"""\bt\(\s*["']([a-z0-9_.]+)["']\s*[,)]""", text))
        used |= set(re.findall(r"""message\(rq,\s*["']([a-z0-9_.]+)["']""", text))
        used |= {f"flash.{m}" for m in re.findall(r"""[?&]m=([a-z_]+)""", text)}
        used |= {f"flash.{m}" for m in re.findall(
            r"""p\.go\([^()]*?,\s*["']([a-z_]+)["']\)""", text)}
        used |= {m for m in re.findall(r"""title_key=["']([a-z_.]+)["']""", text)}
        plural |= set(re.findall(r"""\btn\(\s*["']([a-z0-9_.]+)["']""", text))
        groups |= set(re.findall(r"""\blabel\(\s*["']([a-z_]+)["']""", text))
    assert len(used) > 150
    missing = sorted(k for k in used if not table.has(k))
    assert not missing, f"keys used but not in en.toml: {missing}"
    for key in plural:
        assert table.has(f"{key}.one") and table.has(f"{key}.other"), key
    for group in groups:
        assert table.has(f"{group}.unknown"), group
    for item in ("home", "inbox", "mcp", "vault", "permissions", "activity", "devices",
                 "advanced"):
        assert table.has(f"nav.{item}") and table.has(f"{item}.title")
    with pytest.raises(MissingString):
        table.t("no.such.key")
    # values of every closed set the screens show have a name
    from typing import get_args

    from selfmcp_core.contracts.inbox import InboxTopic, TaintReason
    from selfmcp_core.contracts.types import CallStatus, InstanceState, Trust

    for group, values in (("state", get_args(InstanceState)), ("trust", get_args(Trust)),
                          ("call_status", get_args(CallStatus)),
                          ("notice", get_args(InboxTopic)), ("taint", get_args(TaintReason))):
        for value in values:
            assert table.has(f"{group}.{value}"), (group, value)
    raw = tomllib.loads((ROOT / "strings" / "en.toml").read_text(encoding="utf-8"))
    assert all(ord(ch) < 0x250 for v in Strings(raw).flat.values() for ch in v)


SCREENS = ["/panel/", "/panel/inbox", "/panel/mcp", "/panel/mcp/add", "/panel/vault",
           "/panel/permissions", "/panel/activity",
           "/panel/devices", "/panel/advanced", "/panel/advanced/connections",
           "/panel/advanced/analytics", "/panel/advanced/settings"]


async def test_screens_render_with_table_strings_only(full) -> None:
    seeded = full.seeded
    paths = [*SCREENS, f"/panel/connect/review/{seeded['draft'].id}",
             f"/panel/setup/{seeded['login'].id}", f"/panel/setup/{seeded['svc'].id}",
             f"/panel/mcp/{seeded['svc'].id}", f"/panel/mcp/{seeded['login'].id}",
             *(f"/panel/mcp/{seeded['svc'].id}/{tab}" for tab in
               ("tools", "inbox", "access", "settings", "logs")),
             f"/panel/mcp/{seeded['login'].id}/inbox"]
    english = {}
    for path in paths:
        r = await full.get(path)
        assert r.status_code == 200, path
        english[path] = r.text
        assert "⟦" not in r.text and 'lang="en"' in r.text
    # a confirm page and the setup steps too
    await full.post(f"/panel/setup/{seeded['login'].id}", {"action": "start"})
    paths.append(f"/panel/setup/{seeded['login'].id}")
    full.panel.strings = marker_strings()
    try:
        r = await full.post("/panel/devices/add", {"name": "QzPhone", "kind": "computer"})
        paths.append(r.headers["location"])
        for path in paths:
            r = await full.get(path)
            assert r.status_code == 200, path
            leftovers = [s for s in (_MARK.sub("", v) for v in visible(r.text))
                         if _LETTER.search(s)]
            assert not leftovers, f"{path}: text that is not from en.toml: {leftovers}"
            assert _MARK.search(r.text)
    finally:
        full.panel.strings = load_strings("en")
    # the seeded data is on the real pages, and only inside marked elements
    inbox = english["/panel/inbox"]
    for token in ("QzHello", "QzWhich folder?", "QzFolder", "mail_send"):
        assert token in inbox
    assert not [s for s in visible(inbox) if "Qz" in s]


async def test_login_and_message_pages_use_the_table(env) -> None:
    env.panel.strings = marker_strings()
    try:
        for r in (await env.get("/panel/login"),
                  await env.client.post("/panel/login", data={})):  # no Origin: refused
            leftovers = [s for s in (_MARK.sub("", v) for v in visible(r.text))
                         if _LETTER.search(s)]
            assert not leftovers
    finally:
        env.panel.strings = load_strings("en")

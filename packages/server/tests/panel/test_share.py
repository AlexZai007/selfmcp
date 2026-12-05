"""PLAN M7, WS-Panel: the Share screen (ARCH §15A; ADR 0088, ADR 0089).

Built against the M7 fakes: ``FakeSpaceService`` behind an in-file ``SpacesAdmin`` adapter,
``FakeProvenanceStore``, a small catalog snapshot and the M3 fake vault."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from selfmcp_core import __version__
from selfmcp_core.contracts.catalog import CatalogEntry
from selfmcp_core.contracts.connectors import InstanceRecord
from selfmcp_core.contracts.spaces import (
    LinkGone,
    LinkPerms,
    RevokeReport,
    ShareLink,
    Space,
    SpaceItem,
    SpaceItemKind,
    canonical_note_path,
    free_destination,
)
from selfmcp_core.testing.m7_fakes import FakeProvenanceStore, FakeSpaceService
from selfmcp_server.panel.i18n import load_strings
from selfmcp_server.panel.routes.share import (
    GuestCall,
    GuestView,
    SpacesAdmin,
    parse_emails,
    perms_digest,
    slug,
)

from .conftest import ORIGIN, Env, flash_of
from .test_strings import _LETTER, _MARK, marker_strings, visible

pytestmark = [pytest.mark.m7, pytest.mark.panel]


@dataclass
class MemorySpacesAdmin:
    """``SpacesAdmin`` over ``FakeSpaceService`` (WS-Spaces builds the Postgres one)."""

    svc: FakeSpaceService
    prov: FakeProvenanceStore
    guest_rows: dict[uuid.UUID, list[GuestView]] = field(default_factory=dict)
    calls: list[GuestCall] = field(default_factory=list)
    approvals_seen: list[str | None] = field(default_factory=list)

    async def list_spaces(self) -> Sequence[Space]:
        return list(self.svc.spaces.values())

    async def get_space(self, space_id: uuid.UUID) -> Space | None:
        return self.svc.spaces.get(space_id)

    async def create_space(self, title: str, *, description: str = "",
                           conventions: str = "", who_is_who: str = "") -> Space:
        return self.svc.create_space(title, description=description,
                                     conventions=conventions, who_is_who=who_is_who)

    async def update_space(self, space_id: uuid.UUID, *, title: str, description: str,
                           conventions: str, who_is_who: str) -> Space | None:
        s = self.svc.spaces.get(space_id)
        if s is None:
            return None
        s = replace(s, title=title, description=description, conventions=conventions,
                    who_is_who=who_is_who)
        self.svc.spaces[space_id] = s
        return s

    async def items(self, space_id: uuid.UUID) -> Sequence[SpaceItem]:
        return list(self.svc.items.get(space_id, []))

    async def add_item(self, space_id: uuid.UUID, kind: SpaceItemKind, ref: str) -> SpaceItem:
        return self.svc.add_item(space_id, kind, ref)

    async def remove_item(self, space_id: uuid.UUID, kind: SpaceItemKind, ref: str) -> bool:
        lst = self.svc.items.get(space_id, [])
        it = SpaceItem(space_id, kind, ref)
        if it in lst:
            lst.remove(it)
            return True
        return False

    async def links(self, space_id: uuid.UUID) -> Sequence[ShareLink]:
        return [x for x in self.svc.links.values() if x.space_id == space_id]

    async def create_link(self, space_id: uuid.UUID, *, label: str, perms: LinkPerms,
                          require_login: bool, expires_at: datetime,
                          allowed_emails: Sequence[str] = (),
                          delegation_approval: str | None = None) -> tuple[ShareLink, str]:
        if any(t.delegated for t in perms.tools) and not delegation_approval:
            raise ValueError("delegation needs a fresh passkey approval")
        self.approvals_seen.append(delegation_approval)
        return self.svc.create_link(space_id, label=label, perms=perms,
                                    require_login=require_login,
                                    ttl=expires_at - self.svc.clock(),
                                    allowed_emails=allowed_emails)

    async def rotate(self, link_id: uuid.UUID) -> str:
        return self.svc.rotate(link_id)

    async def renew(self, link_id: uuid.UUID, expires_at: datetime) -> ShareLink | None:
        link = self.svc.links.get(link_id)
        if link is None:
            return None
        self.svc.links[link_id] = replace(link, expires_at=expires_at)
        return self.svc.links[link_id]

    async def revoke(self, link_id: uuid.UUID, *, actor: str) -> RevokeReport:
        return await self.svc.revoke(link_id, actor=actor)

    async def guests(self, link_id: uuid.UUID) -> Sequence[GuestView]:
        return self.guest_rows.get(link_id, [])

    async def activity(self, space_id: uuid.UUID, *, limit: int = 50) -> Sequence[GuestCall]:
        ids = {x.id for x in self.svc.links.values() if x.space_id == space_id}
        return [c for c in self.calls if c.link_id in ids][:limit]

    async def guest_paths(self, space_id: uuid.UUID) -> Sequence[str]:
        return sorted(p for p, r in self.prov.rows.items()
                      if r.space_id == space_id and r.cleared_at is None)

    async def guest_origin(self, principal_id: str) -> tuple[str | None, str, str] | None:
        for lid, rows in self.guest_rows.items():
            for g in rows:
                if g.principal_id == principal_id:
                    link = self.svc.links[lid]
                    return g.display_name, link.label, self.svc.spaces[link.space_id].title
        return None


def entry(i: int, name: str, *, effect: str = "read", upstream: str = "qzsvc",
          status: str = "active", sensitive: bool = False, slots: Sequence[str] = (),
          schema: dict[str, Any] | None = None) -> CatalogEntry:
    return CatalogEntry(id=i, upstream_id=upstream, namespace=upstream, name=name,
                        exposed_name=name, description="", purpose_line="",
                        input_schema=schema or {}, effect=effect,  # type: ignore[arg-type]
                        tags_en=[], tags_ru=[], status=status,  # type: ignore[arg-type]
                        def_hash=f"h{i}", pinned_manual=False, pinned_auto=False,
                        long_running=False, secret_slots=list(slots),
                        sensitive_output=sensitive)


@dataclass
class Snap:
    entries: list[CatalogEntry]


class Catalog:
    def __init__(self, entries: list[CatalogEntry]) -> None:
        self.rows = entries

    async def snapshot(self) -> Snap:
        return Snap(self.rows)


class Registry:
    """Just enough of ``connectors.registry`` for the tool list."""

    def __init__(self) -> None:
        self.rows = [InstanceRecord(id="qzsvc", connector_id="qz", ns="qzsvc",
                                    title="QzService", state="running",
                                    trust="curated", account_label="QzAccount"),
                     InstanceRecord(id="qzcom", connector_id="qzc", ns="qzcom",
                                    title="QzCommunity", state="running", trust="community")]

    async def instances(self) -> list[InstanceRecord]:
        return self.rows

    async def manifest_json(self, iid: str) -> dict[str, Any]:
        return {"network": {"egress": "public"}} if iid == "qzcom" else {}


@dataclass
class Mod:
    registry: Registry


@dataclass
class Share:
    env: Env
    svc: FakeSpaceService
    admin: MemorySpacesAdmin
    prov: FakeProvenanceStore
    catalog: Catalog

    async def space(self, title: str = "Qz Project") -> uuid.UUID:
        r = await self.env.post("/panel/share/spaces", {"title": title,
                                                        "description": "QzAbout"})
        assert flash_of(r) == "space_created", r.headers.get("location")
        return uuid.UUID(r.headers["location"].split("/")[3].split("?")[0])

    async def link(self, sid: uuid.UUID, **form: str) -> httpx.Response:
        data = {"label": "QzFriend", "notes": "read", "files": "none", "thread": "read",
                "days": "30", **form}
        return await self.env.post(f"/panel/share/{sid}/links", data)

    async def shown(self, r: httpx.Response) -> tuple[str, str]:
        """Follow a create/rotate redirect to the one-time page: (html, token)."""
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert "/new/" in loc, loc
        page = await self.env.get(loc)
        assert page.status_code == 200, page.text
        m = re.search(re.escape(ORIGIN) + r"/s/([A-Za-z0-9_-]{43})", page.text)
        assert m, "no share URL on the page"
        return page.text, m.group(1)


@pytest.fixture
async def share(owner: Env) -> Share:
    svc = FakeSpaceService(clock=owner.clock.now)
    prov = FakeProvenanceStore()
    admin = MemorySpacesAdmin(svc, prov)
    port: SpacesAdmin = admin  # the in-file adapter satisfies the port (mypy)
    assert port is admin
    catalog = Catalog([
        entry(1, "qzsvc_list"),
        entry(2, "qzsvc_send", effect="send", slots=["token"]),
        entry(3, "qzsvc_fetch", slots=["token"],
              schema={"properties": {"target_url": {"type": "string"}}}),
        entry(4, "qzsvc_inbox", sensitive=True),
        entry(5, "qzsvc_old", status="changed"),
        entry(6, "notes_read"),
        entry(7, "vault_reveal"),
        entry(8, "qzcom_edit", effect="write", upstream="qzcom"),
        # the owner's own builtins: never offered, never accepted (G27, ADR 0089 #4)
        entry(9, "spaces_thread_post", effect="send", upstream="builtin_spaces"),
        entry(10, "profile_get", upstream="builtin_profile"),
        entry(11, "qzown_draft", effect="send", upstream="qzown"),  # builtin by kind
        entry(12, "qzsvc_ping", slots=["token"],
              schema={"properties": {"host": {"type": "string"},
                                     "security_level": {"type": "integer"}}}),
    ])
    owner.deps.spaces = admin
    owner.deps.provenance = prov
    owner.deps.catalog_store = catalog
    owner.deps.connectors = Mod(Registry())  # type: ignore[assignment]
    return Share(owner, svc, admin, prov, catalog)


# ------------------------------------------------------------------ pure helpers


def test_slug_emails_and_free_destination() -> None:
    assert slug("Qz Project 2!") == "qz-project-2" and slug("...") == "space"
    assert len(slug("a" * 80)) == 32
    assert parse_emails("a@example.org, @Example.com\nb@example.org") == \
        ("a@example.org", "@example.com", "b@example.org")
    assert parse_emails("") == ()
    for bad in ("not-an-address", "@nodot", "a@b"):
        assert parse_emails(bad) is None, bad
    assert parse_emails(",".join(f"u{i}@example.org" for i in range(51))) is None
    # one G15 check for the panel and the module (contracts.spaces)
    for name in ("webhook", "host", "hostname", "domain", "server", "callback", "base_url",
                 "baseUrl", "target_url", "href", "endpoint", "server-name"):
        assert free_destination({"properties": {name: {}}}), name
    assert free_destination({"properties": {"to": {"format": "uri"}}})
    assert free_destination({"properties": {"to": {"format": "hostname"}}})
    assert free_destination({"properties": {"opts": {"properties": {"url": {}}}}})
    assert free_destination({"properties": {"hops": {"items": {"properties": {"host": {}}}}}})
    for name in ("text", "security_level", "during", "hosting_note", "title"):
        assert not free_destination({"properties": {name: {}}}), name
    assert not free_destination(None) and not free_destination({"properties": []})


# ------------------------------------------------------------------ screens


async def test_unwired_share_screen_says_so(owner: Env) -> None:
    r = await owner.get("/panel/share")
    assert r.status_code == 200
    assert load_strings("en").t("share.unavailable") in r.text
    r = await owner.post("/panel/share/spaces", {"title": "Qz"})
    assert flash_of(r) == "share_unavailable"
    r = await owner.get(f"/panel/share/{uuid.uuid4()}")
    assert r.status_code == 404


async def test_create_space_validates_the_title_and_escapes_text(share: Share) -> None:
    env = share.env
    for bad in ("", "The Owner", "admin", "a" * 41, "Qz​X", "<b>x</b>"):
        r = await env.post("/panel/share/spaces", {"title": bad})
        assert flash_of(r) == "share_bad_title", bad
    assert not share.svc.spaces
    r = await env.post("/panel/share/spaces", {"title": "Qz Project",
                                               "description": "<script>x()</script>"})
    sid = uuid.UUID(r.headers["location"].split("/")[3].split("?")[0])
    page = await env.get(f"/panel/share/{sid}")
    assert page.status_code == 200
    assert "<script>x()" not in page.text and "&lt;script&gt;" in page.text
    listing = await env.get("/panel/share")
    assert "Qz Project" in listing.text and f"/panel/share/{sid}" in listing.text
    r = await env.post(f"/panel/share/{sid}/edit", {"title": "Qz Renamed",
                                                    "conventions": "QzRules"})
    assert flash_of(r) == "space_saved" and share.svc.spaces[sid].title == "Qz Renamed"


async def test_items_take_canonical_note_paths_and_file_ids_only(share: Share) -> None:
    env, sid = share.env, await share.space()
    for kind, ref in (("notes", "../etc/"), ("notes", ".selfmcp/x"), ("notes", "/abs"),
                      ("notes", "A/./b"), ("file", "../x"), ("tool", "qzsvc_list"),
                      ("secret", "v_1"), ("chat", "x"),
                      # look-alike paths (bidi override, zero width, fullwidth dots)
                      ("notes", "Notes/\u202eevil"), ("notes", "a/b\u200b/"),
                      ("notes", "\uff0e\uff0e/x"), ("notes", "a/\u2024x/"),
                      ("notes", "a\uff0fb/"), ("notes", "a/\ufeff/")):
        r = await env.post(f"/panel/share/{sid}/items/add", {"kind": kind, "ref": ref})
        assert flash_of(r) == "item_bad", (kind, ref)
    r = await env.post(f"/panel/share/{sid}/items/add", {"kind": "notes",
                                                         "ref": "Projects/Qz/"})
    assert flash_of(r) == "item_added"
    r = await env.post(f"/panel/share/{sid}/items/add", {"kind": "file", "ref": "f_qz1"})
    assert flash_of(r) == "item_added"
    assert [(i.kind, i.ref) for i in share.svc.items[sid]] == \
        [("notes", "Projects/Qz/"), ("file", "f_qz1")]
    r = await env.post(f"/panel/share/{sid}/items/remove", {"kind": "file", "ref": "f_qz1"})
    assert flash_of(r) == "item_removed"
    assert [i.ref for i in share.svc.items[sid]] == ["Projects/Qz/"]
    assert canonical_note_path("Projects/Qz/") == "Projects/Qz/"


async def test_read_link_is_shown_once_with_the_mini_prompts(share: Share) -> None:
    env, sid = share.env, await share.space()
    r = await share.link(sid)
    loc = r.headers["location"]
    assert "/s/" not in loc and not env.approvals.challenges  # no approval for read only
    html, token = await share.shown(r)
    link = await share.svc.resolve_link(token)
    assert link.label == "QzFriend" and link.perms.notes == "read"
    assert link.require_login is False  # read only: login off by default (G4)
    assert link.expires_at == env.clock.now() + timedelta(days=30)
    url = f"{ORIGIN}/s/{token}"
    assert f"claude mcp add --transport http qz-project {url}" in html
    assert "[mcp_servers.qz-project]" in html and f'url = &#34;{url}&#34;' in html
    assert f"selfmcp-installer=={__version__}" in html  # growth line (REQ 6)
    # only its hash is stored; the redirect and the next view never carry it
    assert token not in str(share.svc.links) and token not in loc
    again = await env.get(loc)
    assert again.status_code == 410 and token not in again.text
    space_page = await env.get(f"/panel/share/{sid}")
    assert token not in space_page.text and "QzFriend" in space_page.text


async def test_one_time_page_belongs_to_the_session_that_made_it(share: Share) -> None:
    env, sid = share.env, await share.space()
    r = await share.link(sid)
    loc = r.headers["location"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app),
                                 base_url=ORIGIN) as other:
        env.clock.advance(timedelta(seconds=31))
        await env.sign_in(other)
        assert (await other.get(loc)).status_code == 410
    env.clock.advance(timedelta(minutes=11))
    assert (await env.get(loc)).status_code == 410  # expired handoff


async def test_login_defaults_on_beyond_read_and_the_form_is_checked(share: Share) -> None:
    env, sid = share.env, await share.space()
    _, token = await share.shown(await share.link(sid, notes="write"))
    assert (await share.svc.resolve_link(token)).require_login is True
    _, token = await share.shown(await share.link(sid, notes="write", login="off"))
    off = await share.svc.resolve_link(token)
    assert off.require_login is False
    page = await env.get(f"/panel/share/{sid}")
    assert load_strings("en").t("share.login_off_warn") in page.text
    cases = [({"days": "181"}, "link_bad_expiry"), ({"days": "0"}, "link_bad_expiry"),
             ({"days": "x"}, "link_bad_expiry"), ({"label": "owner"}, "link_bad_label"),
             ({"label": ""}, "link_bad_label"), ({"emails": "nope"}, "link_bad_emails"),
             ({"emails": "a@example.org", "login": "off"}, "link_emails_need_login"),
             ({"notes": "admin"}, "link_bad_perms"), ({"thread": "write"}, "link_bad_perms")]
    before = len(share.svc.links)
    for form, flash in cases:
        assert flash_of(await share.link(sid, **form)) == flash, form
    assert len(share.svc.links) == before
    _, token = await share.shown(await share.link(sid, emails="a@example.org @example.com"))
    assert (await share.svc.resolve_link(token)).allowed_emails == \
        ("a@example.org", "@example.com")


async def test_tool_list_offers_only_shareable_tools(share: Share) -> None:
    env, sid = share.env, await share.space()
    page = (await env.get(f"/panel/share/{sid}")).text
    offered = set(re.findall(r'name="tool:([a-z_]+)"', page))
    assert offered == {"qzsvc_list", "qzsvc_send", "qzsvc_fetch", "qzcom_edit", "qzsvc_ping",
                       "qzown_draft"}
    assert "QzService" in page and "QzAccount" in page
    # untrusted code with egress: every guest call is a draft, so no delegation offered
    assert 'name="delegate:qzcom_edit"' not in page and 'name="delegate:qzsvc_send"' in page
    assert 'name="delegate:qzsvc_list"' not in page
    for name in ("qzsvc_inbox", "qzsvc_old", "notes_read", "vault_reveal", "nope",
                 "spaces_thread_post", "profile_get"):
        r = await share.link(sid, **{f"tool:{name}": "on"})
        assert flash_of(r) == "link_bad_tool", name
    r = await share.link(sid, **{"delegate:qzsvc_send": "on"})  # delegate without grant
    assert flash_of(r) == "link_bad_tool"
    # a crafted POST cannot delegate an always-draft tool (the page never offers it)
    r = await share.link(sid, **{"tool:qzcom_edit": "on", "delegate:qzcom_edit": "on"})
    assert flash_of(r) == "link_bad_tool" and not share.svc.links
    assert not env.approvals.challenges


@dataclass
class Prov:
    kind: str
    trust: str | None = None
    egress: str | None = None


class Upstreams:
    def __init__(self, rows: dict[str, Prov], *, broken: bool = False) -> None:
        self.rows, self.broken = rows, broken

    def provider(self, uid: str) -> Prov | None:
        if self.broken:
            raise RuntimeError("registry down")
        return self.rows.get(uid)


async def test_builtin_rows_and_facts_follow_the_upstream_provider(share: Share) -> None:
    """Builtins by provider kind are hidden; trust and egress come from the provider as
    the guest front reads them, and fail closed when nothing answers."""
    env, sid = share.env, await share.space()
    env.deps.upstreams = Upstreams({
        "qzown": Prov("builtin"),
        "qzsvc": Prov("connector", "curated", "public"),
        "qzcom": Prov("connector", "community", "none")})
    page = (await env.get(f"/panel/share/{sid}")).text
    offered = set(re.findall(r'name="tool:([a-z_]+)"', page))
    assert "qzown_draft" not in offered and "spaces_thread_post" not in offered
    assert flash_of(await share.link(sid, **{"tool:qzown_draft": "on"})) == "link_bad_tool"
    # community code without egress is not always-draft: delegation is offered
    assert 'name="delegate:qzcom_edit"' in page and 'name="delegate:qzsvc_send"' in page
    # the provider has no trust or egress: untrusted code with internet access
    env.deps.upstreams = Upstreams({"qzsvc": Prov("connector")})
    page = (await env.get(f"/panel/share/{sid}")).text
    assert 'name="delegate:qzsvc_send"' not in page
    # neither the registry nor the instance list answers: fail closed as well
    env.deps.upstreams = Upstreams({}, broken=True)
    share.env.deps.connectors = None
    page = (await env.get(f"/panel/share/{sid}")).text
    assert 'name="delegate:qzsvc_send"' not in page
    r = await share.link(sid, **{"tool:qzsvc_send": "on", "delegate:qzsvc_send": "on"})
    assert flash_of(r) == "link_bad_tool"


async def test_plain_tool_grant_is_pinned_and_added_to_the_space(share: Share) -> None:
    sid = await share.space()
    r = await share.link(sid, **{"tool:qzsvc_list": "on", "tool:qzsvc_send": "on",
                                 "delegate:qzsvc_list": "on"})
    _, token = await share.shown(r)
    link = await share.svc.resolve_link(token)
    assert [(t.exposed_name, t.def_hash, t.delegated) for t in link.perms.tools] == \
        [("qzsvc_list", "h1", False), ("qzsvc_send", "h2", False)]  # read: never delegated
    assert link.require_login is True
    assert {(i.kind, i.ref) for i in share.svc.items[sid]} >= \
        {("tool", "qzsvc_list"), ("tool", "qzsvc_send")}


async def test_delegated_tool_needs_a_fresh_passkey(share: Share) -> None:
    env, sid = share.env, await share.space()
    r = await share.link(sid, **{"tool:qzsvc_send": "on", "delegate:qzsvc_send": "on"})
    assert r.headers["location"].startswith("/panel/confirm/") and not share.svc.links
    confirm = await env.get(r.headers["location"])
    assert load_strings("en").t("confirm.explain_passkey") in confirm.text
    bad = await env.approve(r, totp=True)  # a code is not enough
    assert bad.status_code in (400, 403, 410) and not share.svc.links
    r = await share.link(sid, **{"tool:qzsvc_send": "on", "delegate:qzsvc_send": "on"})
    target = env.approvals.challenges[r.headers["location"].rsplit("/", 1)[1]].target.id
    done = await env.approve(r)
    _, token = await share.shown(done)
    link = await share.svc.resolve_link(token)
    assert link.perms.tools[0].delegated is True
    assert share.admin.approvals_seen[-1]  # the fresh approval went to the module
    # the passkey signed these exact grants, not only the space and the label
    assert target == f"share:{sid}:new:" + perms_digest(link.perms, link.require_login,
                                                       link.allowed_emails, link.expires_at)
    other = replace(link.perms, tools=(replace(link.perms.tools[0], delegated=False),))
    assert perms_digest(other, True, (), link.expires_at) != target.rsplit(":", 1)[1]


async def test_secret_pairs_need_an_approval_and_a_bound_tool(share: Share) -> None:
    env, sid = share.env, await share.space()
    bound = await env.vault.add_item("login", "personal", "QzToken", {"password": "x" * 8},
                                     bound_upstreams=["qzsvc"])
    other = await env.vault.add_item("login", "personal", "QzOther", {"password": "y" * 8})
    page = (await env.get(f"/panel/share/{sid}")).text
    assert 'name="secret:qzsvc_send"' in page
    assert 'name="secret:qzsvc_fetch"' not in page  # URL argument: free destination
    assert 'name="secret:qzsvc_ping"' not in page  # host argument: free destination too
    assert 'name="secret:qzsvc_list"' not in page  # no secret slot
    for form in ({"tool:qzsvc_send": "on", "secret:qzsvc_send": other.id},
                 {"secret:qzsvc_send": bound.id},  # tool not granted
                 {"tool:qzsvc_fetch": "on", "secret:qzsvc_fetch": bound.id},
                 {"tool:qzsvc_ping": "on", "secret:qzsvc_ping": bound.id}):
        assert flash_of(await share.link(sid, **form)) == "link_bad_secret", form
    r = await share.link(sid, **{"tool:qzsvc_send": "on", "delegate:qzsvc_send": "on",
                                 "secret:qzsvc_send": bound.id})
    assert flash_of(r) == "link_bad_perms"  # a delegated tool cannot carry a secret
    r = await share.link(sid, **{"tool:qzsvc_send": "on", "secret:qzsvc_send": bound.id})
    assert r.headers["location"].startswith("/panel/confirm/") and not share.svc.links
    confirm = (await env.get(r.headers["location"])).text
    assert "QzToken -&gt; qzsvc_send" in confirm
    _, token = await share.shown(await env.approve(r, totp=True))
    link = await share.svc.resolve_link(token)
    assert [(s.item_id, s.exposed_name) for s in link.perms.secrets] == \
        [(bound.id, "qzsvc_send")]
    assert ("secret", bound.id) in {(i.kind, i.ref) for i in share.svc.items[sid]}
    assert "x" * 8 not in (await env.get(f"/panel/share/{sid}")).text


async def test_no_vault_no_secrets(share: Share) -> None:
    env, sid = share.env, await share.space()
    env.deps.vault = None
    page = (await env.get(f"/panel/share/{sid}")).text
    assert load_strings("en").t("share.secrets_unavailable") in page
    assert 'name="secret:' not in page


async def test_revoke_closes_streams_rejects_drafts_and_stops_the_token(share: Share) -> None:
    env, sid = share.env, await share.space()
    _, token = await share.shown(await share.link(sid, thread="post"))
    link = await share.svc.resolve_link(token)
    closed: list[bool] = []
    share.svc.registry.register(link.id, lambda: closed.append(True))
    share.svc.pending_drafts[link.id] = ["d_1", "d_2"]
    r = await env.post(f"/panel/share/{sid}/links/{link.id}/revoke")
    assert flash_of(r) == "link_revoked" and "n=2" in r.headers["location"]
    assert closed == [True] and not share.svc.pending_drafts.get(link.id)
    with pytest.raises(LinkGone):
        await share.svc.resolve_link(token)
    page = (await env.get(r.headers["location"])).text
    assert f"/links/{link.id}/rotate" not in page and f"/links/{link.id}/renew" not in page
    assert flash_of(await env.post(f"/panel/share/{sid}/links/{link.id}/rotate")) == \
        "link_not_active"
    assert flash_of(await env.post(f"/panel/share/{sid}/links/{link.id}/renew",
                                   {"days": "30"})) == "link_not_active"
    assert flash_of(await env.post(f"/panel/share/{sid}/links/{uuid.uuid4()}/revoke")) == \
        "link_gone"


async def test_rotate_shows_a_new_token_once_and_kills_the_old(share: Share) -> None:
    env, sid = share.env, await share.space()
    _, old = await share.shown(await share.link(sid))
    link = await share.svc.resolve_link(old)
    _, new = await share.shown(await env.post(f"/panel/share/{sid}/links/{link.id}/rotate"))
    assert new != old and (await share.svc.resolve_link(new)).id == link.id
    with pytest.raises(LinkGone):
        await share.svc.resolve_link(old)


async def test_renew_is_bounded(share: Share) -> None:
    env, sid = share.env, await share.space()
    _, token = await share.shown(await share.link(sid, days="1"))
    link = await share.svc.resolve_link(token)
    env.clock.advance(timedelta(days=2))
    with pytest.raises(LinkGone):
        await share.svc.resolve_link(token)
    await env.sign_in()  # the panel session ended meanwhile
    r = await env.post(f"/panel/share/{sid}/links/{link.id}/renew", {"days": "181"})
    assert flash_of(r) == "link_bad_expiry"
    # an expired link comes back with a new address, shown once; the old one stays dead
    r = await env.post(f"/panel/share/{sid}/links/{link.id}/renew", {"days": "90"})
    _, new = await share.shown(r)
    assert new != token and (await share.svc.resolve_link(new)).expires_at == \
        env.clock.now() + timedelta(days=90)
    with pytest.raises(LinkGone):
        await share.svc.resolve_link(token)
    # an active link keeps its address
    r = await env.post(f"/panel/share/{sid}/links/{link.id}/renew", {"days": "10"})
    assert flash_of(r) == "link_renewed"
    assert (await share.svc.resolve_link(new)).expires_at == \
        env.clock.now() + timedelta(days=10)


async def test_guests_activity_and_provenance_clear(share: Share) -> None:
    env, sid = share.env, await share.space()
    _, token = await share.shown(await share.link(sid, notes="write"))
    link = await share.svc.resolve_link(token)
    gid = f"guest:{uuid.uuid4()}"
    share.admin.guest_rows[link.id] = [
        GuestView(gid, link.id, display_name="QzSam", verified=True,
                  last_seen=env.clock.now()),
        GuestView(f"guest:{uuid.uuid4()}", link.id, display_name="the owner", verified=True)]
    share.admin.calls.append(GuestCall(env.clock.now(), gid, link.id, "notes_write", "ok"))
    await share.prov.mark("Projects/Qz/plan.md", sid, gid, "c0ffee")
    page = (await env.get(f"/panel/share/{sid}")).text
    assert 'GUEST &#34;QzSam&#34;' in page
    assert 'GUEST &#34;QzFriend&#34;' in page  # unsafe name falls back to the link label
    assert "the owner" not in page
    assert "notes_write" in page and "Projects/Qz/plan.md" in page
    strings = load_strings("en")
    assert strings.t("share.sum.lead_login") in page  # plain-words summary (G28)
    assert strings.t("share.sum.notes_write", where=strings.t("share.sum.no_notes")) in page
    assert strings.t("share.sum.thread_read") in page
    assert not [s for s in visible(page) if "Qz" in s]  # data only inside marked elements
    r = await env.post(f"/panel/share/{sid}/provenance/clear", {"path": "Other/x.md"})
    assert flash_of(r) == "provenance_gone"
    r = await env.post(f"/panel/share/{sid}/provenance/clear",
                       {"path": "Projects/Qz/plan.md"})
    assert r.headers["location"].startswith("/panel/confirm/")
    assert await share.prov.lookup(["Projects/Qz/plan.md"])  # nothing changed yet
    bad = await env.approve(r, totp=True)  # passkey only
    assert bad.status_code in (400, 403, 410)
    assert await share.prov.lookup(["Projects/Qz/plan.md"])
    r = await env.post(f"/panel/share/{sid}/provenance/clear",
                       {"path": "Projects/Qz/plan.md"})
    done = await env.approve(r)
    assert flash_of(done) == "provenance_cleared"
    assert not await share.prov.lookup(["Projects/Qz/plan.md"])


async def test_guest_draft_approve_page_names_the_guest(share: Share) -> None:
    env, sid = share.env, await share.space()
    _, token = await share.shown(await share.link(sid))
    link = await share.svc.resolve_link(token)
    gid = f"guest:{uuid.uuid4()}"
    share.admin.guest_rows[link.id] = [GuestView(gid, link.id, "QzSam", verified=True)]
    env.outbox.add("d_guest", "qzsvc_send", principal_id=gid)
    r = await env.post("/panel/inbox/draft/d_guest/approve")
    page = (await env.get(r.headers["location"])).text
    assert ("Requested by GUEST &#34;QzSam&#34; via link &#34;QzFriend&#34; "
            "(space &#34;Qz Project&#34;)") in page
    head = page.index('class="guest-origin"')  # its own block, above the draft details
    assert head < page.index("<dl>") and head < page.index("qzsvc_send")
    assert load_strings("en").t("confirm.guest_draft") in page
    env.outbox.add("d_owner", "qzsvc_send")
    page = (await env.get((await env.post("/panel/inbox/draft/d_owner/approve"))
                          .headers["location"])).text
    assert "Requested by" not in page


async def test_share_pages_use_table_strings_only(share: Share) -> None:
    env, sid = share.env, await share.space()
    await env.vault.add_item("login", "personal", "QzToken", {"password": "x" * 8},
                             bound_upstreams=["qzsvc"])
    await env.post(f"/panel/share/{sid}/items/add", {"kind": "notes", "ref": "Qz/"})
    r = await share.link(sid, notes="write", login="off", emails="")
    link_id = next(iter(share.svc.links))
    share.admin.guest_rows[link_id] = [GuestView(f"guest:{uuid.uuid4()}", link_id, "QzSam",
                                                 verified=True)]
    env.panel.strings = marker_strings()
    try:
        pages = [await env.get(r.headers["location"]), await env.get("/panel/share"),
                 await env.get(f"/panel/share/{sid}")]
        for page in pages:
            assert page.status_code == 200
            leftovers = [s for s in (_MARK.sub("", v) for v in visible(page.text))
                         if _LETTER.search(s)]
            assert not leftovers, leftovers
            assert not re.search(r"<script(?![^>]*\bsrc=)|\sstyle=|\son[a-z]+=", page.text)
    finally:
        env.panel.strings = load_strings("en")


async def test_share_routes_need_the_owner(share: Share) -> None:
    env, sid = share.env, await share.space()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app),
                                 base_url=ORIGIN) as anon:
        assert (await anon.get("/panel/share")).headers["location"] == "/panel/login"
        r = await anon.post(f"/panel/share/{sid}/links", data={"label": "x"},
                            headers={"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"})
        assert r.status_code == 401
    r = await share.link(sid)
    r = await env.client.post(f"/panel/share/{sid}/links", data={"label": "QzX"},
                              headers={"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 403  # no CSRF token


async def test_panel_drives_the_real_spaces_module(share: Share) -> None:
    """``ModuleAdmin`` over WS-Spaces' ``SpacesModule`` on its memory repo: the same
    screen flow, with the module's own checks (items before grants, def_hash, fresh
    approval for delegation)."""
    from selfmcp_server.modules.spaces import build_module, tool_info_from_entry
    from selfmcp_server.modules.spaces.repo import MemorySpaceRepo
    from selfmcp_server.panel.routes.share import ModuleAdmin

    env = share.env
    by_name = {e.exposed_name: e for e in share.catalog.rows}

    async def lookup(name: str) -> Any:
        e = by_name.get(name)
        if e is None:
            return None
        return tool_info_from_entry(e, provider_kind="builtin" if e.upstream_id == "qzown"
                                    else None)

    mod = build_module(MemorySpaceRepo(), clock=env.clock, tool_lookup=lookup)
    env.deps.spaces = ModuleAdmin(mod)
    env.deps.provenance = mod.provenance
    sid = await share.space()
    # notes read without a notes folder in the space: the module refuses, nothing is made,
    # and the tool items this attempt added are taken out again
    assert flash_of(await share.link(sid, **{"tool:qzsvc_list": "on"})) == "link_refused"
    assert not list(await mod.service.items(sid))
    # the module refuses builtins on its own, also when the panel is bypassed
    for name in ("spaces_thread_post", "profile_get", "qzown_draft"):
        with pytest.raises(ValueError, match="built-in"):
            await env.deps.spaces.add_item(sid, "tool", name)
    info = await lookup("qzsvc_ping")
    assert info.free_destination  # same G15 answer as the panel
    await env.post(f"/panel/share/{sid}/items/add", {"kind": "notes", "ref": "Qz/"})
    _, token = await share.shown(await share.link(sid, **{"tool:qzsvc_list": "on"}))
    link = await mod.service.resolve_link(token)
    assert [(t.exposed_name, t.def_hash) for t in link.perms.tools] == [("qzsvc_list", "h1")]
    r = await share.link(sid, label="QzTwo", **{"tool:qzsvc_send": "on",
                                                "delegate:qzsvc_send": "on"})
    _, token2 = await share.shown(await env.approve(r))
    assert (await mod.service.resolve_link(token2)).perms.tools[0].delegated
    page = (await env.get(f"/panel/share/{sid}")).text
    assert "QzTwo" in page and token not in page
    r = await env.post(f"/panel/share/{sid}/links/{link.id}/revoke")
    assert flash_of(r) == "link_revoked"
    with pytest.raises(LinkGone):
        await mod.service.resolve_link(token)

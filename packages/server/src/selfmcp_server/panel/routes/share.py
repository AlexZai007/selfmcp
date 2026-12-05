"""Share (PLAN M7; ARCH §15A; ADR 0088, ADR 0089): spaces, their items, guest share links.

The owner creates a space, adds notes folders and files, and makes share links with
per-type permissions, an expiry (≤ 180 d), optional login and tool / use-only secret
grants. A new or rotated link's token is shown exactly once, on a one-time page, with the
mini-prompts for Claude Code, Codex and claude.ai and the "get your own SelfMCP" line.
Links are listed with their guests, can be renewed, rotated and revoked; guest activity
and guest-written note paths are shown per space.

Approval rules (ADR 0089): a link that grants a use-only secret needs a passkey or a code;
a link with a delegated tool, and clearing guest provenance of a note, need a passkey. The
approval target carries a digest of the exact grants. Renewing an expired link also gives
it a new address (ADR 0089 #8). Everything else is a plain owner POST (session + CSRF +
Origin + Sec-Fetch-Site).

The panel talks to WS-Spaces through ``SpacesAdmin`` (``PanelDeps.spaces``) and to
``ProvenanceStore`` (``PanelDeps.provenance``); either may be missing, and the screen says
so instead of failing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol, cast

from fastapi.responses import Response

from selfmcp_core import __version__
from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.notes_git import protected
from selfmcp_core.contracts.spaces import (
    DEFAULT_LINK_TTL,
    GUEST_TOOLS,
    MAX_LINK_TTL,
    NEVER_FOR_GUESTS,
    NEVER_FOR_GUESTS_PREFIXES,
    CatalogFacts,
    LinkPerms,
    PermsError,
    RevokeReport,
    SecretGrant,
    ShareLink,
    Space,
    SpaceItem,
    SpaceItemKind,
    ToolGrant,
    canonical_note_path,
    check_expiry,
    default_require_login,
    free_destination,
    guest_draft_header,
    is_builtin_upstream,
    normalize_email,
    safe_display_name,
    share_url,
)
from selfmcp_core.scrub import register_secret
from selfmcp_server.panel.core import Panel, Rq

log = logging.getLogger("selfmcp.panel")

HOME = "/panel/share"
HANDOFF_TTL = timedelta(minutes=10)
MAX_HANDOFFS = 20
TEXT_MAX = 2000
REF_MAX = 300
MAX_EMAILS = 50
_DOMAIN_RE = re.compile(r"^@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,63}$")
INSTALLER = "uvx --from selfmcp-installer=={version} selfmcp-install start --local"


# ------------------------------------------------------------------ the port (WS-Spaces)


@dataclass(frozen=True)
class GuestView:
    """A guest of one link: anonymous (``verified=False``) or one verified address."""

    principal_id: str  # "guest:<uuid>"
    link_id: uuid.UUID
    display_name: str | None = None  # passes ``safe_display_name`` before rendering
    verified: bool = False
    first_seen: datetime | None = None
    last_seen: datetime | None = None


@dataclass(frozen=True)
class GuestCall:
    """One ``tool_call`` row of a guest in a space (``principal_kind=guest``)."""

    ts: datetime
    principal_id: str
    link_id: uuid.UUID | None
    tool: str
    status: str
    draft_id: str | None = None


class SpacesAdmin(Protocol):
    """Owner-side setup of spaces and links. ``create_link`` stores only the token's hash
    and returns the token once. Refusals raise ``ValueError`` (``PermsError`` is one).
    ``ModuleAdmin`` adapts WS-Spaces' ``SpacesModule`` (slot ``spaces``) to it."""

    async def list_spaces(self) -> Sequence[Space]: ...
    async def get_space(self, space_id: uuid.UUID) -> Space | None: ...
    async def create_space(self, title: str, *, description: str = "",
                           conventions: str = "", who_is_who: str = "") -> Space: ...
    async def update_space(self, space_id: uuid.UUID, *, title: str, description: str,
                           conventions: str, who_is_who: str) -> Space | None: ...
    async def items(self, space_id: uuid.UUID) -> Sequence[SpaceItem]: ...
    async def add_item(self, space_id: uuid.UUID, kind: SpaceItemKind,
                       ref: str) -> SpaceItem: ...
    async def remove_item(self, space_id: uuid.UUID, kind: SpaceItemKind, ref: str) -> bool: ...
    async def links(self, space_id: uuid.UUID) -> Sequence[ShareLink]: ...
    async def create_link(self, space_id: uuid.UUID, *, label: str, perms: LinkPerms,
                          require_login: bool, expires_at: datetime,
                          allowed_emails: Sequence[str] = (),
                          delegation_approval: str | None = None
                          ) -> tuple[ShareLink, str]:
        """``delegation_approval``: the challenge id of the fresh passkey approval the
        panel obtained when a tool grant is delegated (G17)."""
        ...
    async def rotate(self, link_id: uuid.UUID) -> str: ...
    async def renew(self, link_id: uuid.UUID, expires_at: datetime) -> ShareLink | None: ...
    async def revoke(self, link_id: uuid.UUID, *, actor: str) -> RevokeReport: ...
    async def guests(self, link_id: uuid.UUID) -> Sequence[GuestView]: ...
    async def activity(self, space_id: uuid.UUID, *, limit: int = 50) -> Sequence[GuestCall]: ...
    async def guest_paths(self, space_id: uuid.UUID) -> Sequence[str]:
        """Note paths of this space whose guest provenance the owner has not cleared."""
        ...
    async def guest_origin(self, principal_id: str) -> tuple[str | None, str, str] | None:
        """(display name, link label, space title) of a guest, for its draft pages."""
        ...


# ------------------------------------------------------------------ pure helpers


def slug(title: str) -> str:
    """Client-side server name for the mini-prompts: ``[a-z0-9-]``, ≤ 32."""
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:32].strip("-")
    return s or "space"


def installer_line() -> str:
    return INSTALLER.format(version=__version__)


def prompts(p: Panel, title: str, url: str) -> dict[str, str]:
    """The texts the owner copies to the guest (REQ "Guest share links" 2 and 6)."""
    s = slug(title)
    growth = p.t("share.growth", command=installer_line())
    return {
        "claude_code": p.t("share.prompt.claude_code", title=title, slug=s, url=url)
        + "\n" + growth,
        "codex": p.t("share.prompt.codex", title=title, slug=s, url=url) + "\n"
        + f'[mcp_servers.{s}]\nurl = "{url}"\n' + growth,
        "claude_ai": p.t("share.prompt.claude_ai", title=title, url=url) + "\n" + growth,
    }


def parse_emails(raw: str) -> tuple[str, ...] | None:
    """Addresses or ``@domain`` entries, comma / space / newline separated; None = bad."""
    out: list[str] = []
    for part in re.split(r"[\s,;]+", raw.strip()):
        if not part:
            continue
        if part.startswith("@"):
            if not _DOMAIN_RE.match(part):
                return None
            entry = part.lower()
        else:
            e = normalize_email(part)
            if e is None:
                return None
            entry = e
        if entry not in out:
            out.append(entry)
    return tuple(out) if len(out) <= MAX_EMAILS else None


def shareable(entry: Any, provider_kind: str | None = None) -> bool:
    """Catalog rows a guest may be given (G12, G13, G27): active, not sensitive output,
    not a guest tool name, not a never-for-guests name, and not a row of a builtin
    provider (``builtin_*`` upstream or provider kind ``builtin``: the owner's own
    ``spaces_*``, scaffold, outbox, profile... tools)."""
    name = str(entry.exposed_name)
    if entry.status != "active" or getattr(entry, "sensitive_output", False):
        return False
    if is_builtin_upstream(str(entry.upstream_id), provider_kind):
        return False
    return not (name in GUEST_TOOLS or name in NEVER_FOR_GUESTS
                or name.startswith(NEVER_FOR_GUESTS_PREFIXES))


def perms_digest(perms: LinkPerms, require_login: bool, emails: Sequence[str],
                 expires_at: datetime) -> str:
    """Short digest of exactly what a new link grants: part of the approval target, so a
    passkey or code confirms these grants and not only the space and label (G17)."""
    blob = json.dumps({"perms": perms.to_json(), "login": require_login,
                       "emails": list(emails), "expires": expires_at.isoformat()},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def link_summary(p: Panel, link: ShareLink, notes: Sequence[str],
                 facts: Mapping[str, CatalogFacts]) -> list[str]:
    """What a link lets its holder do, in plain words (G28). ``facts``: current catalog
    facts by tool name (a tool missing there reads as "waits for your approval")."""
    perms = link.perms
    where = ", ".join(notes) or p.t("share.sum.no_notes")
    out = [p.t("share.sum.lead_login" if link.require_login else "share.sum.lead_anyone")]
    if perms.notes != "none":
        out.append(p.t(f"share.sum.notes_{perms.notes}", where=where))
    if perms.files != "none":
        out.append(p.t(f"share.sum.files_{perms.files}"))
    if perms.thread != "none":
        out.append(p.t(f"share.sum.thread_{perms.thread}"))
    for g in perms.tools:
        f = facts.get(g.exposed_name)
        if f is None or f.always_draft or (f.effect != "read" and not g.delegated):
            key = "share.sum.tool_draft"
        elif f.effect == "read":
            key = "share.sum.tool_read"
        else:
            key = "share.sum.tool_delegated"
        out.append(p.t(key, tool=g.exposed_name))
    if perms.secrets:
        out.append(p.tn("share.sum.secrets", len(perms.secrets)))
    if len(out) == 1:
        out.append(p.t("share.sum.overview_only"))
    return out


def guest_label(g: GuestView, link_label: str) -> str:
    """Server-prefixed text for a guest (G5): ``GUEST "<name>"``."""
    name = safe_display_name(g.display_name) if g.verified else None
    return f'GUEST "{name or safe_display_name(link_label) or "guest"}"'


# ------------------------------------------------------------------ routes


@dataclass
class _Handoff:
    session_hash: bytes
    space_id: uuid.UUID
    link_id: uuid.UUID
    token: str
    expires_at: datetime


def add(p: Panel) -> None:
    handoffs: dict[str, _Handoff] = {}

    def admin() -> Any:
        return getattr(p.d, "spaces", None)

    def uid(raw: str) -> uuid.UUID | None:
        try:
            return uuid.UUID(raw)
        except ValueError:
            return None

    def space_url(sid: uuid.UUID) -> str:
        return f"{HOME}/{sid}"

    def hand_off(rq: Rq, sid: uuid.UUID, lid: uuid.UUID, token: str) -> str:
        """Park the fresh token for one view by this session; the URL carries a nonce,
        never the token (G1)."""
        register_secret(token)  # never in a log line, even by accident
        now = p.d.clock.now()
        for k in [k for k, h in handoffs.items() if h.expires_at <= now]:
            del handoffs[k]
        while len(handoffs) >= MAX_HANDOFFS:
            handoffs.pop(next(iter(handoffs)))
        key = secrets.token_urlsafe(18)
        handoffs[key] = _Handoff(rq.owner.id_hash, sid, lid, token, now + HANDOFF_TTL)
        return f"{space_url(sid)}/new/{key}"

    def provider_of(upstream_id: str) -> Any:
        getter = getattr(p.d.upstreams, "provider", None)
        if getter is None:
            return None
        try:
            return getter(upstream_id)
        except Exception:
            return None

    async def tools_view() -> list[dict[str, Any]]:
        """Shareable catalog rows with what the owner must know (effect, account,
        egress warning). Trust and egress come from the upstream provider, as the guest
        front reads them; without it, from the connector instance; when neither answers,
        the row counts as untrusted code with internet access (fail closed)."""
        store = p.d.catalog_store
        if store is None:
            return []
        try:
            snap = await store.snapshot()
        except Exception:
            return []
        inst: dict[str, Any] = {}
        mod = p.d.connectors
        if mod is not None:
            try:
                for i in await mod.registry.instances():
                    mj = await mod.registry.manifest_json(i.id)
                    net = mj.get("network") if isinstance(mj, Mapping) else None
                    egress = net.get("egress", "none") if isinstance(net, Mapping) else "none"
                    inst[i.id] = (i, str(egress))
            except Exception:  # the list still works without instance details
                inst = {}
        out = []
        for e in sorted(snap.entries, key=lambda e: e.exposed_name):
            prov = provider_of(e.upstream_id)
            if not shareable(e, getattr(prov, "kind", None)):
                continue
            i, inst_egress = inst.get(e.upstream_id, (None, None))
            if prov is not None:
                trust = str(getattr(prov, "trust", None) or "community")
                egress = str(getattr(prov, "egress", None) or "any")
            elif i is not None:
                trust = str(getattr(i, "trust", None) or "community")
                egress = str(inst_egress or "any")
            else:
                trust, egress = "community", "any"
            facts = CatalogFacts(def_hash=e.def_hash, status=e.status, effect=e.effect,
                                 sensitive_output=e.sensitive_output,
                                 trust=trust, egress=egress)
            out.append({"e": e, "facts": facts,
                        "instance": getattr(i, "title", None),
                        "account": getattr(i, "account_label", None),
                        "secret_ok": bool(e.secret_slots)
                        and not free_destination(e.input_schema)})
        return out

    async def secrets_view(tools: list[dict[str, Any]]) -> tuple[dict[str, list[Any]], bool]:
        """Per tool: vault items bound to its upstream (use-only candidates)."""
        vault = p.d.vault
        if vault is None:
            return {}, False
        try:
            items = await vault.list_meta()
        except Exception:  # locked or not answering: no secrets on this screen now
            return {}, False
        out: dict[str, list[Any]] = {}
        for t in tools:
            if t["secret_ok"]:
                ok = [m for m in items if t["e"].upstream_id in m.bound_upstreams]
                if ok:
                    out[t["e"].exposed_name] = ok
        return out, True

    # ---- list of spaces

    @p.get(HOME)
    async def spaces_list(rq: Rq) -> Response:
        a = admin()
        rows: list[dict[str, Any]] = []
        if a is not None:
            now = p.d.clock.now()
            for s in await a.list_spaces():
                links = await a.links(s.id)
                rows.append({"s": s, "active": sum(1 for x in links
                                                   if x.state(now) == "active")})
        return p.page(rq, "share.html", section="share", title_key="share.title",
                      rows=rows, available=a is not None, installer=installer_line())

    @p.post(f"{HOME}/spaces")
    async def space_create(rq: Rq) -> Response:
        a = admin()
        title = safe_display_name(rq.field("title"))
        if a is None:
            return p.go(HOME, "share_unavailable")
        if title is None:
            return p.go(HOME, "share_bad_title")
        texts = {k: rq.field(k)[:TEXT_MAX] for k in ("description", "conventions",
                                                      "who_is_who")}
        try:
            s = await a.create_space(title, **texts)
        except ValueError:
            return p.go(HOME, "share_bad_title")
        return p.go(space_url(s.id), "space_created")

    # ---- one space

    async def space_of(rq: Rq) -> tuple[Any, Space] | None:
        a, sid = admin(), uid(rq.path("space_id"))
        if a is None or sid is None:
            return None
        s = await a.get_space(sid)
        return (a, s) if s is not None else None

    @p.get(HOME + "/{space_id}")
    async def space_page(rq: Rq) -> Response:
        got = await space_of(rq)
        if got is None:
            return p.message(rq, "share.gone", 404, back=HOME)
        a, s = got
        now = p.d.clock.now()
        items = list(await a.items(s.id))
        tools = await tools_view()
        facts = {t["e"].exposed_name: t["facts"] for t in tools}
        notes = [i.ref for i in items if i.kind == "notes"]
        links = []
        labels: dict[uuid.UUID, str] = {}
        for link in sorted(await a.links(s.id), key=lambda x: x.created_at, reverse=True):
            labels[link.id] = link.label
            guests = [{"g": g, "label": guest_label(g, link.label)}
                      for g in await a.guests(link.id)]
            links.append({"l": link, "state": link.state(now), "guests": guests,
                          "tools": [t.exposed_name for t in link.perms.tools],
                          "delegated": [t.exposed_name for t in link.perms.tools
                                        if t.delegated],
                          "secrets": len(link.perms.secrets),
                          "summary": link_summary(p, link, notes, facts),
                          "login_warn": not link.require_login and link.perms.beyond_read})
        activity = [{"c": c, "link": labels.get(c.link_id) if c.link_id else None}
                    for c in await a.activity(s.id, limit=50)]
        secret_choices, vault_ok = await secrets_view(tools)
        paths = list(await a.guest_paths(s.id))
        return p.page(rq, "share_space.html", section="share", title_key="share.space_title",
                      s=s, items=items, links=links, activity=activity, tools=tools,
                      secret_choices=secret_choices, vault_ok=vault_ok,
                      guest_paths=paths, provenance=p.d.provenance is not None,
                      default_notes="read" if any(i.kind == "notes" for i in items)
                      else "none",
                      default_days=DEFAULT_LINK_TTL.days, max_days=MAX_LINK_TTL.days,
                      installer=installer_line())

    @p.post(HOME + "/{space_id}/edit")
    async def space_edit(rq: Rq) -> Response:
        got = await space_of(rq)
        if got is None:
            return p.go(HOME, "space_gone")
        a, s = got
        title = safe_display_name(rq.field("title"))
        if title is None:
            return p.go(space_url(s.id), "share_bad_title")
        texts = {k: rq.field(k)[:TEXT_MAX] for k in ("description", "conventions",
                                                      "who_is_who")}
        try:
            await a.update_space(s.id, title=title, **texts)
        except ValueError:
            return p.go(space_url(s.id), "share_bad_title")
        return p.go(space_url(s.id), "space_saved")

    @p.post(HOME + "/{space_id}/items/add")
    async def item_add(rq: Rq) -> Response:
        got = await space_of(rq)
        if got is None:
            return p.go(HOME, "space_gone")
        a, s = got
        kind, ref = rq.field("kind"), rq.field("ref")
        if kind == "notes":
            try:
                ref = canonical_note_path(ref)
            except ValueError:
                return p.go(space_url(s.id), "item_bad")
            if protected(ref):
                return p.go(space_url(s.id), "item_bad")
        elif kind == "file":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ref):
                return p.go(space_url(s.id), "item_bad")
        else:  # tools and secrets come in with a link's grants only
            return p.go(space_url(s.id), "item_bad")
        if len(ref) > REF_MAX:
            return p.go(space_url(s.id), "item_bad")
        try:
            await a.add_item(s.id, kind, ref)
        except ValueError:
            return p.go(space_url(s.id), "item_bad")
        return p.go(space_url(s.id), "item_added")

    @p.post(HOME + "/{space_id}/items/remove")
    async def item_remove(rq: Rq) -> Response:
        got = await space_of(rq)
        if got is None:
            return p.go(HOME, "space_gone")
        a, s = got
        kind, ref = rq.field("kind"), rq.field("ref")
        if kind not in ("notes", "file", "secret", "tool") or not ref:
            return p.go(space_url(s.id), "item_bad")
        removed = await a.remove_item(s.id, kind, ref)
        return p.go(space_url(s.id), "item_removed" if removed else "item_bad")

    # ---- links

    @p.post(HOME + "/{space_id}/links")
    async def link_create(rq: Rq) -> Response:
        got = await space_of(rq)
        if got is None:
            return p.go(HOME, "space_gone")
        a, s = got
        back = space_url(s.id)
        label = safe_display_name(rq.field("label"))
        if label is None:
            return p.go(back, "link_bad_label")
        try:
            days = int(rq.field("days") or DEFAULT_LINK_TTL.days)
        except ValueError:
            return p.go(back, "link_bad_expiry")
        now = p.d.clock.now()
        try:
            expires_at = check_expiry(now, now + timedelta(days=days))
        except ValueError:
            return p.go(back, "link_bad_expiry")
        emails = parse_emails(rq.field("emails"))
        if emails is None:
            return p.go(back, "link_bad_emails")
        # tools and secrets: only rows the owner can see now, pinned to their def_hash
        by_name = {t["e"].exposed_name: t for t in await tools_view()}
        picked = sorted(k for k, v in rq.fields("tool:").items() if v == "on")
        delegate = {k for k, v in rq.fields("delegate:").items() if v == "on"}
        grants: list[ToolGrant] = []
        for name in picked:
            t = by_name.get(name)
            if t is None:
                return p.go(back, "link_bad_tool")
            if name in delegate and t["facts"].always_draft:
                return p.go(back, "link_bad_tool")  # every guest call drafts anyway
            delegated = name in delegate and t["e"].effect != "read"
            grants.append(ToolGrant(name, t["e"].def_hash, delegated))
        if delegate - set(picked):
            return p.go(back, "link_bad_tool")
        secret_choices, _ = await secrets_view(list(by_name.values()))
        secret_titles: list[str] = []
        pairs: list[SecretGrant] = []
        for name, item in sorted(rq.fields("secret:").items()):
            item = item.strip()
            if not item:
                continue
            ok = {m.id: m for m in secret_choices.get(name, [])}
            if name not in picked or item not in ok:
                return p.go(back, "link_bad_secret")
            pairs.append(SecretGrant(item, name))
            secret_titles.append(f"{ok[item].title} -> {name}")
        try:
            perms = LinkPerms(notes=rq.field("notes") or "none",  # type: ignore[arg-type]
                              files=rq.field("files") or "none",  # type: ignore[arg-type]
                              thread=rq.field("thread") or "none",  # type: ignore[arg-type]
                              tools=tuple(grants), secrets=tuple(pairs)).validate()
        except PermsError:
            return p.go(back, "link_bad_perms")
        # G4: on beyond read; an address allow-list only means something with sign-in
        wanted = default_require_login(perms) or bool(emails)
        login = rq.field("login", "on" if wanted else "off") == "on"
        if emails and not login:
            return p.go(back, "link_emails_need_login")

        async def make(approval: str | None = None) -> str:
            # items first: a grant only counts for an item of the space; the ones this
            # attempt added are taken out again if the link is refused
            have = {(i.kind, i.ref) for i in await a.items(s.id)}
            grant_items = [("tool", g.exposed_name) for g in grants] + \
                [("secret", sg.item_id) for sg in pairs]
            added: list[tuple[str, str]] = []
            try:
                for kind, ref in grant_items:
                    if (kind, ref) not in have:
                        await a.add_item(s.id, kind, ref)
                        added.append((kind, ref))
                link, token = await a.create_link(
                    s.id, label=label, perms=perms, require_login=login,
                    expires_at=expires_at, allowed_emails=emails,
                    delegation_approval=approval)
            except ValueError:  # PermsError and the module's refusals
                for kind, ref in added:
                    try:
                        await a.remove_item(s.id, kind, ref)
                    except Exception:
                        log.warning("share: could not take back a refused link's item",
                                    extra={"fields": {"event": "share_item_rollback_failed",
                                                      "module": "panel", "kind": kind}})
                return back + "?m=link_refused"
            log.info("share link created", extra={"fields": {
                "event": "share_link_created", "module": "panel", "link_id": str(link.id),
                "space_id": str(s.id), "tools": len(grants), "secrets": len(pairs),
                "require_login": login}})
            return hand_off(rq, s.id, link.id, token)

        if not pairs and not any(g.delegated for g in grants):
            return p.go(await make())

        async def run(token: ApprovalToken) -> str:
            # the module checks that a delegated grant came with this fresh approval
            return await make(token.challenge_id if token.method == "passkey" else None)

        details = [(p.t("confirm.d.space"), s.title), (p.t("confirm.d.link"), label),
                   *[(p.t("confirm.d.tool"), g.exposed_name + (
                       " (" + p.t("share.delegated") + ")" if g.delegated else ""))
                     for g in grants],
                   *[(p.t("confirm.d.secret"), x) for x in secret_titles]]
        digest = perms_digest(perms, login, emails, expires_at)
        return await p.confirm(rq, "connection.widen", f"share:{s.id}:new:{digest}",
                               back=back, run=run, summary=p.t("confirm.share_link"),
                               details=details,
                               require_passkey=any(g.delegated for g in grants))

    @p.get(HOME + "/{space_id}/new/{key}")
    async def link_shown_once(rq: Rq) -> Response:
        h = handoffs.get(rq.path("key"))
        a = admin()
        if h is None or h.expires_at <= p.d.clock.now() or a is None \
                or h.session_hash != rq.owner.id_hash or str(h.space_id) != rq.path("space_id"):
            return p.message(rq, "share.shown_once", 410, back=HOME)
        del handoffs[rq.path("key")]  # one view: a reload or a second tab gets nothing
        s = await a.get_space(h.space_id)
        link = next((x for x in await a.links(h.space_id) if x.id == h.link_id), None)
        if s is None or link is None:
            return p.message(rq, "share.gone", 404, back=HOME)
        url = share_url(p.d.public_url, h.token)
        return p.page(rq, "share_new.html", section="share", title_key="share.new_title",
                      s=s, link=link, url=url, prompts=prompts(p, s.title, url),
                      login_warn=not link.require_login and link.perms.beyond_read)

    async def link_of(rq: Rq) -> tuple[Any, Space, ShareLink] | None:
        got = await space_of(rq)
        lid = uid(rq.path("link_id"))
        if got is None or lid is None:
            return None
        a, s = got
        link = next((x for x in await a.links(s.id) if x.id == lid), None)
        return (a, s, link) if link is not None else None

    @p.post(HOME + "/{space_id}/links/{link_id}/revoke")
    async def link_revoke(rq: Rq) -> Response:
        got = await link_of(rq)
        if got is None:
            return p.go(HOME, "link_gone")
        a, s, link = got
        report = await a.revoke(link.id, actor="owner")
        log.info("share link revoked", extra={"fields": {
            "event": "share_link_revoked", "module": "panel", "link_id": str(link.id),
            "streams_closed": report.streams_closed, "jobs_cancelled": report.jobs_cancelled,
            "drafts_rejected": report.drafts_rejected}})
        return p.go(f"{space_url(s.id)}?n={report.drafts_rejected}", "link_revoked")

    @p.post(HOME + "/{space_id}/links/{link_id}/rotate")
    async def link_rotate(rq: Rq) -> Response:
        got = await link_of(rq)
        if got is None:
            return p.go(HOME, "link_gone")
        a, s, link = got
        if link.state(p.d.clock.now()) != "active":
            return p.go(space_url(s.id), "link_not_active")
        try:
            token = await a.rotate(link.id)
        except ValueError:
            return p.go(space_url(s.id), "link_not_active")
        return p.go(hand_off(rq, s.id, link.id, token))

    @p.post(HOME + "/{space_id}/links/{link_id}/renew")
    async def link_renew(rq: Rq) -> Response:
        got = await link_of(rq)
        if got is None:
            return p.go(HOME, "link_gone")
        a, s, link = got
        now = p.d.clock.now()
        if link.revoked_at is not None:
            return p.go(space_url(s.id), "link_not_active")
        try:
            days = int(rq.field("days") or DEFAULT_LINK_TTL.days)
            expires_at = check_expiry(now, now + timedelta(days=days))
        except ValueError:
            return p.go(space_url(s.id), "link_bad_expiry")
        token: str | None = None
        if link.state(now) == "expired":
            # ADR 0089 #8: the old address may have leaked while the link was dead, so a
            # revived link gets a new one (shown once) before it works again
            try:
                token = await a.rotate(link.id)
            except ValueError:
                return p.go(space_url(s.id), "link_not_active")
        try:
            await a.renew(link.id, expires_at)
        except ValueError:
            return p.go(space_url(s.id), "link_bad_expiry")
        if token is None:
            return p.go(space_url(s.id), "link_renewed")
        return p.go(hand_off(rq, s.id, link.id, token))

    # ---- provenance of guest-written notes (G18)

    @p.post(HOME + "/{space_id}/provenance/clear")
    async def provenance_clear(rq: Rq) -> Response:
        got = await space_of(rq)
        if got is None:
            return p.go(HOME, "space_gone")
        a, s = got
        back = space_url(s.id)
        path, store = rq.field("path"), p.d.provenance
        if store is None or path not in await a.guest_paths(s.id):
            return p.go(back, "provenance_gone")

        async def run(token: ApprovalToken) -> str:
            ok = await store.clear(path, actor="owner")
            return back + ("?m=provenance_cleared" if ok else "?m=provenance_gone")

        return await p.confirm(rq, "connection.widen", f"provenance:{s.id}:{path}",
                               back=back, run=run, summary=p.t("confirm.provenance_clear"),
                               details=[(p.t("confirm.d.space"), s.title),
                                        (p.t("confirm.d.note"), path)],
                               require_passkey=True)


async def draft_details(p: Panel, principal_id: str) -> list[tuple[str, str]]:
    """Server-rendered "Requested by GUEST ..." row for a guest draft's approve page
    (G16). Empty for owner drafts."""
    if not principal_id.startswith("guest:"):
        return []
    a = getattr(p.d, "spaces", None)
    origin = None
    if a is not None:
        try:
            origin = await a.guest_origin(principal_id)
        except Exception:
            origin = None
    name, label, title = origin if origin is not None else (None, "", "")
    return [(p.t("confirm.d.requested_by"), guest_draft_header(name, label, title))]


class ModuleAdmin:
    """``SpacesAdmin`` over WS-Spaces' ``SpacesModule`` (``modules.spaces``, slot
    ``spaces``). Its ``SpacesError`` becomes ``PermsError`` (a ``ValueError``). Guest
    activity (``activity``) is not offered by the module yet and answers empty until it
    is; ``guests``, ``guest_paths`` and ``guest_origin`` come from ``Spaces``."""

    def __init__(self, mod: Any) -> None:
        self.mod = mod
        self.svc = mod.service

    async def _call(self, name: str, *args: Any, **kw: Any) -> Any:
        try:
            return await getattr(self.svc, name)(*args, **kw)
        except ValueError:
            raise
        except Exception as exc:
            if type(exc).__name__ == "SpacesError":
                raise PermsError(str(exc)) from exc
            raise

    async def _optional(self, name: str, default: Any, *args: Any, **kw: Any) -> Any:
        for owner in (self.svc, self.mod):
            fn = getattr(owner, name, None)
            if fn is not None:
                return await fn(*args, **kw)
        return default

    async def list_spaces(self) -> Sequence[Space]:
        return list(await self.svc.list_spaces())

    async def get_space(self, space_id: uuid.UUID) -> Space | None:
        return cast(Space | None, await self.svc.get_space(space_id))

    async def create_space(self, title: str, *, description: str = "",
                           conventions: str = "", who_is_who: str = "") -> Space:
        return cast(Space, await self._call("create_space", title, description=description,
                                            conventions=conventions, who_is_who=who_is_who))

    async def update_space(self, space_id: uuid.UUID, *, title: str, description: str,
                           conventions: str, who_is_who: str) -> Space | None:
        return cast(Space | None, await self._call(
            "update_space", space_id, title=title, description=description,
            conventions=conventions, who_is_who=who_is_who))

    async def items(self, space_id: uuid.UUID) -> Sequence[SpaceItem]:
        return list(await self.svc.items(space_id))

    async def add_item(self, space_id: uuid.UUID, kind: SpaceItemKind, ref: str) -> SpaceItem:
        return cast(SpaceItem, await self._call("add_item", space_id, kind, ref))

    async def remove_item(self, space_id: uuid.UUID, kind: SpaceItemKind, ref: str) -> bool:
        return bool(await self._call("remove_item", space_id, kind, ref))

    async def links(self, space_id: uuid.UUID) -> Sequence[ShareLink]:
        return list(await self.svc.list_links(space_id))

    async def create_link(self, space_id: uuid.UUID, *, label: str, perms: LinkPerms,
                          require_login: bool, expires_at: datetime,
                          allowed_emails: Sequence[str] = (),
                          delegation_approval: str | None = None
                          ) -> tuple[ShareLink, str]:
        return cast(tuple[ShareLink, str], await self._call(
            "create_link", space_id, label=label, perms=perms, require_login=require_login,
            expires_at=expires_at, allowed_emails=allowed_emails,
            delegation_approval=delegation_approval))

    async def rotate(self, link_id: uuid.UUID) -> str:
        return str(await self._call("rotate", link_id))

    async def renew(self, link_id: uuid.UUID, expires_at: datetime) -> ShareLink | None:
        return cast(ShareLink | None, await self._call("renew", link_id, expires_at))

    async def revoke(self, link_id: uuid.UUID, *, actor: str) -> RevokeReport:
        return cast(RevokeReport, await self._call("revoke", link_id, actor=actor))

    async def guests(self, link_id: uuid.UUID) -> Sequence[GuestView]:
        return list(await self._optional("guests", (), link_id))

    async def activity(self, space_id: uuid.UUID, *, limit: int = 50) -> Sequence[GuestCall]:
        return list(await self._optional("activity", (), space_id, limit=limit))

    async def guest_paths(self, space_id: uuid.UUID) -> Sequence[str]:
        return list(await self._optional("guest_paths", (), space_id))

    async def guest_origin(self, principal_id: str) -> tuple[str | None, str, str] | None:
        return cast(tuple[str | None, str, str] | None,
                    await self._optional("guest_origin", None, principal_id))

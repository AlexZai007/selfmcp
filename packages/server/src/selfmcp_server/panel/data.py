"""Read models shared by Home and Inbox: what waits for the owner, gathered from the
outbox, connector updates, effect declarations, upstream questions and notices."""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from selfmcp_server.panel.deps import PanelDeps

log = logging.getLogger(__name__)
REVIEW_KEY = "_review"  # connectors.registry.REVIEW_KEY
PREVIEW_CHARS = 2000
BADGE_TRUST = frozenset({"first_party", "curated"})


@dataclass(frozen=True)
class DraftCard:
    draft: Any  # contracts.outbox.Draft
    preview: str | None


@dataclass(frozen=True)
class UpdateCard:
    id: str
    connector_id: str
    from_digest: str
    to_digest: str
    changed: tuple[str, ...]


@dataclass(frozen=True)
class EffectsCard:
    connector_id: str
    title: str
    trust: str
    read: int
    write: int
    send: int
    networked: bool


@dataclass(frozen=True)
class QuestionField:
    name: str
    title: str
    kind: str  # text | number | checkbox | select
    options: tuple[str, ...] = ()
    required: bool = False


@dataclass(frozen=True)
class QuestionCard:
    id: str
    title: str
    trust: str
    mode: str
    message: str
    tool: str
    client: str
    asked_by: str
    created_at: Any
    host: str | None = None
    url: str | None = None
    fields: tuple[QuestionField, ...] = ()


@dataclass
class InboxData:
    drafts: list[DraftCard] = field(default_factory=list)
    updates: list[UpdateCard] = field(default_factory=list)
    effects: list[EffectsCard] = field(default_factory=list)
    questions: list[QuestionCard] = field(default_factory=list)
    notices: list[Any] = field(default_factory=list)  # contracts.inbox.InboxItem
    connect: list[Any] = field(default_factory=list)  # connectors.review.Draft
    failed: list[str] = field(default_factory=list)  # sections whose backend failed

    @property
    def total(self) -> int:
        return (len(self.drafts) + len(self.updates) + len(self.effects)
                + len(self.questions) + len(self.notices) + len(self.connect))


def short_digest(d: str | None) -> str:
    if not d:
        return "-"
    return d if len(d) <= 19 else d[:19] + "…"


def question_fields(schema: Mapping[str, Any] | None) -> tuple[QuestionField, ...]:
    props = (schema or {}).get("properties") or {}
    required = {str(x) for x in (schema or {}).get("required") or []}
    out = []
    for name, p in props.items():
        if not isinstance(p, Mapping):
            continue
        options = p.get("enum")
        if options is None and isinstance(p.get("oneOf"), list):
            options = [o.get("const") for o in p["oneOf"] if isinstance(o, Mapping)]
        typ = p.get("type")
        kind = ("select" if options else "checkbox" if typ == "boolean"
                else "number" if typ in ("integer", "number") else "text")
        out.append(QuestionField(str(name), str(p.get("title") or name), kind,
                                 tuple(str(o) for o in options or ()), str(name) in required))
    return tuple(out)


def _effects_cards(connectors: Sequence[Any], live: set[str]) -> list[EffectsCard]:
    out = []
    for c in connectors:
        mj = c.manifest_json
        declared = mj.get("effects")
        if c.trust in BADGE_TRUST or c.id not in live or not isinstance(declared, Mapping):
            continue
        if (mj.get(REVIEW_KEY) or {}).get("accept_effects"):
            continue
        n = {k: len(list(declared.get(k) or [])) for k in ("read", "write", "send")}
        if not (n["read"] or n["write"]):
            continue
        net = mj.get("network")
        egress = net.get("egress", "none") if isinstance(net, Mapping) else "none"
        out.append(EffectsCard(c.id, str(mj.get("title") or c.id), c.trust, n["read"],
                               n["write"], n["send"], egress != "none"))
    return out


async def inbox_data(d: PanelDeps, *, previews: bool = True) -> InboxData:
    out = InboxData()

    async def section(name: str, fn: Any) -> None:
        try:
            await fn()
        except Exception as exc:  # one broken backend must not blank the Inbox
            log.warning("panel inbox section failed", extra={"fields": {
                "event": "panel_section_failed", "module": "panel", "section": name,
                "error": type(exc).__name__}})
            out.failed.append(name)

    async def drafts() -> None:
        for dr in await d.outbox.list("pending", 50):
            text = None
            if previews:
                try:
                    pv = await d.outbox.preview(dr.id)
                except Exception:
                    pv = None
                if pv:
                    text = json.dumps(pv, indent=1, ensure_ascii=False,
                                      default=str)[:PREVIEW_CHARS]
            out.drafts.append(DraftCard(dr, text))

    async def connectors() -> None:
        mod = d.connectors
        assert mod is not None
        reg = mod.registry
        for u in await reg.store.updates(status="pending"):
            man = u.diff.get("manifest") if isinstance(u.diff, Mapping) else None
            keys = [k for k in u.diff if k != "manifest"]
            if isinstance(man, Mapping):
                keys += [str(k) for k in man.get("changed_keys") or []]
            out.updates.append(UpdateCard(str(u.id), u.connector_id,
                                          short_digest(u.from_digest),
                                          short_digest(u.to_digest), tuple(sorted(keys))))
        live = {i.connector_id for i in await reg.instances() if i.state != "removed"}
        out.effects = _effects_cards(await reg.store.connectors(), live)
        if mod.review is not None:
            out.connect = [x for x in await mod.review.drafts.all() if x.status == "pending"]

    async def questions() -> None:
        assert d.questions is not None
        for it in await d.questions.items(pending_only=True):
            out.questions.append(QuestionCard(
                id=it.id, title=it.title, trust=it.trust, mode=it.mode, message=it.message,
                tool=it.tool, client=it.client or "", asked_by=it.asked_by or "owner",
                created_at=it.created_at, host=it.host, url=it.url,
                fields=question_fields(it.schema)))

    async def notices() -> None:
        assert d.inbox is not None
        out.notices = list(await d.inbox.list(status="pending", kinds=["notice"], limit=50))

    if d.outbox is not None and hasattr(d.outbox, "list"):
        await section("drafts", drafts)
    if d.connectors is not None:
        await section("connectors", connectors)
    if d.questions is not None:
        await section("questions", questions)
    if d.inbox is not None:
        await section("notices", notices)
    return out


async def accept_effects(mod: Any, connector_id: str) -> None:
    """Owner accepted the effects a non-curated connector declares (ARCH §4.10)."""
    reg = mod.registry
    setter = getattr(reg, "set_review", None)
    if setter is not None:
        await setter(connector_id, accept_effects=True, actor="owner")
        return
    conn = await reg.connector(connector_id)
    if conn is None:
        raise KeyError(connector_id)
    mj = dict(conn.manifest_json)
    mj[REVIEW_KEY] = {**(mj.get(REVIEW_KEY) or {}), "accept_effects": True}
    await reg.store.put_connector(dataclasses.replace(conn, manifest_json=mj))
    await reg.store.audit(actor="owner", action="review.effects_accepted",
                          connector_id=connector_id, detail={"via": "panel"})
    if mod.hub is not None:
        await mod.hub.connector_changed(connector_id)

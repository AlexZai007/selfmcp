"""Migration plan: client MCP entries -> connector drafts, device capabilities, offers
(ARCH §4.14 (5), §13.5, §13.8; PLAN M5 "migration through ``selfmcp_core.connectors.infer``").

Every ``mcp_entry`` finding runs through ``infer_entry`` (owner channel, offline). Then:

| inference | action | in the client after the rewrite |
|---|---|---|
| ``draft`` | a connector draft (or ``duplicate`` of an earlier one) | removed |
| ``superseded`` | not recreated; the first-party connector is offered (same account) | removed |
| ``device_capability`` | recorded as a ``local_mcps`` device fact | kept |
| ``unsupported`` / ``rejected`` | reported | kept |

Placement (ADR 0085): every entry carries inference's advice (default ``device`` or
``server``, the reason, whether it can run on a server at all). The owner's choice per item
key (``placement``) overrides it: ``server`` re-runs inference with ``placement="server"``
(a draft unless the entry cannot run on a server), ``device`` keeps a would-be draft in the
client as a device capability.

Duplicates: two entries with the same source (catalog id, package, image, or remote URL
without query) are one draft, but only when the later entry brings no secret the first one
lacks or holds differently; otherwise the later entry is its own draft (nothing is lost).
Claude Code **project** entries are never removed (they belong to that project).

Secret values (``owner_values`` and, for superseded entries, secret-shaped values found
by name or value) stay in memory as ``SecretStr`` until they reach the vault; ``public()``
holds none of them, so the plan can be logged and shown to the installing agent.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import SecretStr

from selfmcp_core.connectors.infer import EMPTY_CATALOG, InferCatalog, Inference, Outcome
from selfmcp_core.connectors.secretscan import is_secret, secret_value_reason, split_url
from selfmcp_core.contracts.devices import safe_fact_value
from selfmcp_core.contracts.types import Placement
from selfmcp_installer.contracts.findings import Finding, infer_entry
from selfmcp_installer.contracts.types import ClientId
from selfmcp_installer.migrate.unwrap import unwrap_cmd

Action = Literal["draft", "duplicate", "device_capability", "superseded", "unsupported",
                 "rejected"]
SELF = "self"
NOT_MOVED = "the server could not take it; it stays in the client"
_SLOT = re.compile(r"[^a-z0-9_]+")
_FACT = re.compile(r"[^a-z0-9._-]+")


@dataclass(frozen=True)
class PlannedSecret:
    """One value bound for the vault. ``title`` is generic (no value, no account name)."""

    slot: str
    title: str
    value: SecretStr = field(repr=False)


@dataclass(frozen=True)
class MigrationItem:
    key: str  # client/name, or client/project:<dir>/name
    client: ClientId
    scope: str
    name: str
    config_path: Path
    config_source: str
    outcome: Outcome
    action: Action
    inference: Mapping[str, Any]  # ``Inference.public()``: no secret values
    draft_id: str | None = None
    catalog_id: str | None = None
    duplicate_of: str | None = None
    superseded_by: str | None = None
    unwrapped: bool = False
    project: str | None = None
    reason: str | None = None
    secrets: tuple[PlannedSecret, ...] = field(default=(), repr=False)
    placement: Mapping[str, Any] | None = None  # PlacementAdvice.public()
    chosen: Placement | None = None  # the owner's choice, if any

    @property
    def movable(self) -> bool:
        """Could run on the server (the owner may choose "move to the server")."""
        return bool(self.placement and self.placement.get("movable"))

    @property
    def default_placement(self) -> Placement:
        if self.placement and self.placement.get("default") in ("device", "server"):
            return self.placement["default"]  # type: ignore[no-any-return]
        return "device" if self.action == "device_capability" else "server"

    @property
    def kept(self) -> bool:
        """Stays in the client config after the rewrite."""
        return self.action in ("device_capability", "unsupported", "rejected") \
            or self.scope == "project"

    def public(self) -> dict[str, Any]:
        return {"key": self.key, "client": self.client, "scope": self.scope,
                "name": self.name, "config_source": self.config_source,
                "outcome": self.outcome, "action": self.action, "draft_id": self.draft_id,
                "catalog_id": self.catalog_id, "duplicate_of": self.duplicate_of,
                "superseded_by": self.superseded_by, "unwrapped": self.unwrapped,
                "kept": self.kept, "reason": self.reason,
                "secret_slots": sorted(s.slot for s in self.secrets),
                "placement": None if self.placement is None else dict(self.placement),
                "chosen": self.chosen}


@dataclass(frozen=True)
class DraftPlan:
    draft_id: str
    name: str  # entry name of the first entry that produced it
    manifest: Mapping[str, Any]  # never holds a secret value
    catalog_id: str | None
    origin: str  # "config file <path>"
    sources: tuple[str, ...]  # item keys merged into this draft
    secrets: tuple[PlannedSecret, ...] = field(default=(), repr=False)

    def public(self) -> dict[str, Any]:
        return {"draft_id": self.draft_id, "name": self.name, "catalog_id": self.catalog_id,
                "sources": list(self.sources), "secret_slots": [s.slot for s in self.secrets]}


@dataclass(frozen=True)
class MigrationPlan:
    items: tuple[MigrationItem, ...]
    drafts: tuple[DraftPlan, ...]
    offered: tuple[str, ...]  # first-party connector ids offered for superseded entries
    local_mcps: tuple[str, ...]  # device fact values

    def item(self, key: str) -> MigrationItem:
        for it in self.items:
            if it.key == key:
                return it
        raise KeyError(key)

    def removals(self, client: ClientId) -> dict[Path, tuple[str, ...]]:
        """Entry names to remove after ``client`` is verified, per config file."""
        out: dict[Path, list[str]] = {}
        for it in self.items:
            if it.client == client and not it.kept:
                out.setdefault(it.config_path, []).append(it.name)
        return {p: tuple(v) for p, v in out.items()}

    def kept(self, client: ClientId) -> tuple[str, ...]:
        return tuple(it.name for it in self.items if it.client == client and it.kept)

    def clients(self) -> tuple[ClientId, ...]:
        seen: list[ClientId] = []
        for it in self.items:
            if it.client not in seen:
                seen.append(it.client)
        return tuple(seen)

    def vault_secrets(self) -> tuple[PlannedSecret, ...]:
        """Every value bound for the vault: draft slots, then superseded entries. Titles
        are unique per value (``plan_migration`` checks it)."""
        out = [s for d in self.drafts for s in d.secrets]
        out += [s for it in self.items if it.action == "superseded" for s in it.secrets]
        return tuple(out)

    def item_secrets(self, it: MigrationItem) -> tuple[PlannedSecret, ...]:
        """The vault values an item's removal depends on (a duplicate: its draft's)."""
        if it.action == "duplicate" and it.draft_id is not None:
            return next((d.secrets for d in self.drafts if d.draft_id == it.draft_id), ())
        return it.secrets

    def keeping(self, draft_ids: set[str], why: str = NOT_MOVED) -> MigrationPlan:
        """The plan with these drafts not moved (the server could not take them): their
        items stay in the clients like an unsupported entry (ADR 0103)."""
        if not draft_ids:
            return self
        items = tuple(replace(it, action="unsupported", reason=why, draft_id=None)
                      if it.draft_id in draft_ids and it.action in ("draft", "duplicate")
                      else it for it in self.items)
        return MigrationPlan(items, tuple(d for d in self.drafts
                                          if d.draft_id not in draft_ids),
                             self.offered, self.local_mcps)

    def public(self) -> dict[str, Any]:
        return {"items": [i.public() for i in self.items],
                "drafts": [d.public() for d in self.drafts],
                "offered": list(self.offered), "local_mcps": list(self.local_mcps)}


# ------------------------------------------------------------------ helpers

def source_key(inf: Inference) -> str | None:
    """What makes two entries the same server."""
    if inf.catalog_id:
        return f"catalog:{inf.catalog_id}"
    draft = inf.draft
    if not draft:
        return None
    src = draft.get("source") or {}
    kind = src.get("kind")
    if kind == "remote":
        p = urlsplit(str(src.get("url", "")))
        return f"remote:{p.scheme}://{(p.hostname or '').lower()}{p.path.rstrip('/')}"
    if kind in ("npm", "pypi"):
        return f"{kind}:{str(src.get('identifier', '')).lower()}"
    if kind == "oci":
        return f"oci:{src.get('image') or src.get('identifier')}"
    if kind == "git":
        return f"git:{src.get('url') or src.get('repo')}"
    return f"{kind}:{json.dumps(src, sort_keys=True)}"


def fact_name(name: str) -> str | None:
    """An entry name as a ``local_mcps`` fact value, or ``None`` if it cannot be one."""
    v = _FACT.sub("-", name.strip().lower()).strip("-._")[:40].rstrip("-._")
    return v if v and safe_fact_value(v) else None


def _slot(raw: str) -> str:
    s = _SLOT.sub("_", raw.strip().lower()).strip("_")[:40]
    return s or "secret"


def _scan_entry(entry: Mapping[str, Any]) -> dict[str, str]:
    """Secret-shaped values of an entry inference did not draft (superseded): env and
    header values by name or value, URL query credentials, ``--flag=value`` and
    ``--flag value`` args by value or flag name."""
    found: dict[str, str] = {}

    def add(name: str, value: str) -> None:
        slot = _slot(name)
        base, n = slot, 2
        while slot in found and found[slot] != value:
            slot, n = f"{base}_{n}", n + 1
        found[slot] = value

    for group in ("env", "headers", "http_headers"):
        for k, v in (entry.get(group) or {}).items():
            if isinstance(v, str) and v.strip() and is_secret(str(k), v):
                add(str(k), v)
    for ukey in ("url", "serverUrl"):
        url = entry.get(ukey)
        if isinstance(url, str):
            for k, v in split_url(url)[1].items():
                add(k, v)
    prev: str | None = None
    for a in [str(x) for x in entry.get("args") or []]:
        if a.startswith("-") and "=" in a:
            flag, _, val = a.partition("=")
            if val and is_secret(flag.lstrip("-"), val):
                add(flag.lstrip("-"), val)
            prev = None
            continue
        if prev is not None and is_secret(prev, a):
            add(prev, a)
        elif not a.startswith("-") and secret_value_reason(a) is not None:
            add("arg", a)
        prev = a.lstrip("-") if a.startswith("-") else None
    return found


def _secrets(prefix: str, values: Mapping[str, str]) -> tuple[PlannedSecret, ...]:
    return tuple(PlannedSecret(slot, f"mcp/{prefix}/{slot}", SecretStr(v))
                 for slot, v in sorted(values.items()))


def superseded_prefix(key: str) -> str:
    """Vault title prefix of a superseded item: unique per item key (two clients, or user
    and project scope, may use the same entry name), and generic (no entry name)."""
    return "sup-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _check_titles(secrets: Sequence[PlannedSecret]) -> None:
    seen: dict[str, str] = {}
    for s in secrets:
        v = s.value.get_secret_value()
        if seen.setdefault(s.title, v) != v:
            raise ValueError(f"two different values share the vault title {s.title}")


def _same_or_subset(dup: Mapping[str, str], primary: Mapping[str, str]) -> bool:
    return all(slot in primary and primary[slot] == v for slot, v in dup.items())


# ------------------------------------------------------------------ planner

def item_key(payload: Mapping[str, Any]) -> str:
    project = payload.get("project")
    return (f"{payload['client']}/project:{project}/{payload['name']}" if project is not None
            else f"{payload['client']}/{payload['name']}")


KEPT_BY_OWNER = "kept on this computer by your choice; it stays in the client"


def plan_migration(findings: Sequence[Finding],
                   catalog: InferCatalog = EMPTY_CATALOG,
                   placement: Mapping[str, Placement] | None = None) -> MigrationPlan:
    items: list[MigrationItem] = []
    drafts: list[DraftPlan] = []
    by_source: dict[str, tuple[int, Mapping[str, str]]] = {}  # key -> (draft index, values)
    ids: list[str] = []
    offered: list[str] = []
    local: list[str] = []
    for f in findings:
        if f.kind != "mcp_entry" or f.payload["name"] == SELF:
            continue
        p = f.payload
        project = p.get("project")
        client: ClientId = p["client"]
        key = item_key(p)
        chosen = (placement or {}).get(key) if project is None else None
        pref: Literal["auto", "server"] = "server" if chosen == "server" else "auto"
        inf = infer_entry(f, catalog, existing_ids=tuple(ids), placement=pref).single
        unwrapped = False
        if inf.outcome == "rejected":
            body, changed = unwrap_cmd(p["entry"])
            if changed:
                f2 = Finding("mcp_entry", f.source_path, f.os, {**p, "entry": body},
                             f.sensitivity)
                inf = infer_entry(f2, catalog, existing_ids=tuple(ids),
                                  placement=pref).single
                unwrapped = True
        advice = inf.placement.public() if inf.placement is not None else None
        base: dict[str, Any] = dict(
            key=key, client=client, scope=p["scope"], name=p["name"],
            config_path=f.source_path, config_source=str(p.get("config_source", "")),
            outcome=inf.outcome, inference=inf.public(), catalog_id=inf.catalog_id,
            unwrapped=unwrapped, project=project, reason=inf.reason, placement=advice,
            chosen=chosen)
        if chosen == "device" and inf.outcome == "draft":
            # the owner keeps a would-be server draft in the client (ADR 0085)
            fn = fact_name(p["name"])
            if fn and fn not in local:
                local.append(fn)
            items.append(MigrationItem(**{**base, "outcome": "device_capability",
                                          "reason": KEPT_BY_OWNER,
                                          "placement": {**(advice or {}), "movable": True}},
                                       action="device_capability"))
            continue
        if inf.outcome == "draft" and inf.draft is not None:
            values = dict(inf.owner_values)
            skey = source_key(inf)
            hit = by_source.get(skey) if skey else None
            if hit is not None and _same_or_subset(values, hit[1]):
                d = drafts[hit[0]]
                drafts[hit[0]] = DraftPlan(d.draft_id, d.name, d.manifest, d.catalog_id,
                                           d.origin, (*d.sources, key), d.secrets)
                items.append(MigrationItem(**base, action="duplicate", draft_id=d.draft_id,
                                           duplicate_of=d.sources[0]))
                continue
            draft_id = str(inf.draft["id"])
            ids.append(draft_id)
            secrets = _secrets(draft_id, values)
            drafts.append(DraftPlan(draft_id, p["name"], inf.draft, inf.catalog_id,
                                    f"config file {f.source_path}", (key,), secrets))
            if skey and skey not in by_source:
                by_source[skey] = (len(drafts) - 1, values)
            items.append(MigrationItem(**base, action="draft", draft_id=draft_id,
                                       secrets=secrets))
        elif inf.outcome == "superseded":
            sup = inf.superseded_by.connector_id if inf.superseded_by else None
            if sup and sup not in offered:
                offered.append(sup)
            values = _scan_entry(p["entry"])
            items.append(MigrationItem(**base, action="superseded", superseded_by=sup,
                                       secrets=_secrets(superseded_prefix(key), values)))
        elif inf.outcome == "device_capability":
            fn = fact_name(p["name"])
            if fn and fn not in local:
                local.append(fn)
            items.append(MigrationItem(**base, action="device_capability"))
        else:
            items.append(MigrationItem(**base, action=inf.outcome))
    plan = MigrationPlan(tuple(items), tuple(drafts), tuple(sorted(offered)),
                         tuple(sorted(local)))
    _check_titles(plan.vault_secrets())
    return plan

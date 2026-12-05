"""Review backend: paste -> draft -> owner review (probes) -> approve -> install
(ARCH §4.14; ADR 0020 #12, #13, #36).

* ``paste`` runs WS-C1 ``infer`` **offline** for either channel; it never calls the prober.
* Model channel (``connect`` or any tool argument): at most 10 drafts per connection per
  hour; detected secret values are dropped (never vaulted, never stored, slots show empty).
* Owner channel (panel paste, CLI, installer config file): detected values are moved into
  new owner items before the draft is stored; the draft keeps only item refs + origin.
* ``review`` is the only place network probes run, and only for the owner.
* ``approve`` (owner) parses the stored draft, derives the source origin, installs.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.connectors.infer import generic_description
from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.connectors import (
    ConnectorError,
    InstanceRecord,
    OriginKind,
    QuotaExceeded,
    SourceOrigin,
)
from selfmcp_core.contracts.types import InputChannel
from selfmcp_core.scrub import default_scrubber
from selfmcp_server.connectors import policy
from selfmcp_server.connectors.ports import Infer, ParseManifest, Prober
from selfmcp_server.connectors.registry import (
    NO_RUNTIME_TEXT,
    ConnectorService,
    NoRuntime,
    ReviewChoices,
)

MODEL_DRAFTS_PER_HOUR = 10  # per connection (ADR 0020 #36)
DRAFT_TTL = timedelta(days=7)
DraftStatus = Literal["pending", "approved", "rejected"]
NO_RUNTIME = "no_runtime"  # draft outcome: a package source on a server without runners
_ORIGIN_BY_DETECTED: dict[str, OriginKind] = {"git": "git", "registry": "registry"}


class OwnerItems(Protocol):
    """Creates owner items for owner-channel values (``FileSecretStore.add_owner_item``)."""

    async def add_owner_item(self, value: str) -> str: ...
    async def bind_existing(self, upstream_id: str, slot: str, ref: str) -> None: ...


@dataclass
class Draft:
    id: str
    created_at: str
    channel: InputChannel
    principal_id: str
    connection_id: str | None
    outcome: str
    inference: dict[str, Any]  # ``Inference.public()``: never holds a secret value
    secret_refs: dict[str, str] = field(default_factory=dict)  # slot -> owner item ref
    secret_origin: str | None = None
    probes: dict[str, Any] = field(default_factory=dict)
    status: DraftStatus = "pending"
    instance_id: str | None = None
    # ADR 0100: config files given with the paste. Plain ones keep their content here;
    # secret ones are owner items in the vault (path -> ref), never content
    files: list[dict[str, str]] = field(default_factory=list)
    file_refs: dict[str, str] = field(default_factory=dict)
    file_notes: list[str] = field(default_factory=list)

    @property
    def manifest(self) -> dict[str, Any] | None:
        d = self.inference.get("draft")
        return d if isinstance(d, dict) else None


class DraftStore(Protocol):
    async def put(self, d: Draft) -> None: ...
    async def get(self, draft_id: str) -> Draft | None: ...
    async def all(self) -> list[Draft]: ...


class MemoryDraftStore:
    def __init__(self) -> None:
        self.items: dict[str, Draft] = {}

    async def put(self, d: Draft) -> None:
        self.items[d.id] = d

    async def get(self, draft_id: str) -> Draft | None:
        return self.items.get(draft_id)

    async def all(self) -> list[Draft]:
        return sorted(self.items.values(), key=lambda d: d.created_at)


class FileDraftStore:
    """One JSON file per draft (mode 0600) under ``<data>/connectors/drafts``; the CLI and
    the web process share it. Drafts never hold secret values, only item refs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()

    def _path(self, draft_id: str) -> Path:
        if not draft_id.startswith("d_") or not draft_id[2:].replace("-", "").replace(
                "_", "").isalnum():
            raise ConnectorError("bad draft id")
        return self.root / f"{draft_id}.json"

    async def put(self, d: Draft) -> None:
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            p = self._path(d.id)
            tmp = p.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(asdict(d), fh, sort_keys=True)
            os.replace(tmp, p)

    async def get(self, draft_id: str) -> Draft | None:
        p = self._path(draft_id)
        if not p.exists():
            return None
        return Draft(**json.loads(p.read_text(encoding="utf-8")))

    async def all(self) -> list[Draft]:
        if not self.root.exists():
            return []
        out = [Draft(**json.loads(p.read_text(encoding="utf-8")))
               for p in self.root.glob("d_*.json")]
        return sorted(out, key=lambda d: d.created_at)


class ReviewBackend:
    def __init__(self, registry: ConnectorService, drafts: DraftStore, *, infer: Infer,
                 parse_manifest: ParseManifest, prober: Prober | None = None,
                 owner_items: OwnerItems | None = None, clock: Clock = system_clock) -> None:
        self.registry = registry
        self.drafts = drafts
        self._infer = infer
        self._parse = parse_manifest
        self.prober = prober
        self.owner_items = owner_items
        self.clock = clock
        # ADR 0096: ``pkgmeta.RegistryLookup`` (latest version + README env names) at
        # install time; None = a package without a version is refused by the runner
        self.lookup: Any = None

    # ---- paste (offline, both channels)
    async def paste(self, text: str, *, channel: InputChannel,
                    principal: Principal | None = None,
                    origin_label: str | None = None,
                    to_server: bool = False, keep_values: bool = False,
                    files: Sequence[Mapping[str, Any]] = ()) -> list[Draft]:
        """``to_server``: the owner's "move to the server" of a local MCP (Devices screen,
        ADR 0085); inference then ignores the signals that keep it on the computer. Owner
        channel only."""
        conn_id = str(principal.connection_id) if principal is not None else None
        if channel == "model":
            if to_server:
                raise ConnectorError("only the owner can move a local MCP to the server")
            await self._check_quota(conn_id)
        if keep_values:  # ADR 0096: the owner's AI installs with the values it has
            items = self._infer(text, channel, keep_values=True)
        else:
            items = (self._infer(text, channel, placement="server") if to_server
                     else self._infer(text, channel))
        out: list[Draft] = []
        for inf in items:
            if channel == "model":
                await self._check_quota(conn_id)
            refs: dict[str, str] = {}
            if (channel == "owner" or keep_values) and inf.owner_values:
                if self.owner_items is None:
                    raise ConnectorError("no secret store for pasted values")
                for slot, value in inf.owner_values.items():
                    default_scrubber.add_secret(value)
                    refs[slot] = await self.owner_items.add_owner_item(value)
            pub = default_scrubber.scrub_obj(inf.public())
            outcome = inf.outcome
            if outcome == "draft" and not self.runnable(pub):
                # refused up front: no draft the owner could approve into an instance
                # that can never run on this server (ADR 0095)
                outcome = NO_RUNTIME
            d = Draft(id=f"d_{secrets.token_urlsafe(9)}", created_at=self.clock.now().isoformat(),
                      channel=channel,
                      principal_id=principal.principal_id if principal else "owner",
                      connection_id=conn_id, outcome=outcome, inference=pub,
                      secret_refs=refs,
                      secret_origin=(origin_label or "panel paste") if refs else None)
            if outcome == "draft" and files:
                await self._take_files(d, files, keep=channel == "owner" or keep_values)
            if outcome != "draft":
                # ADR 0096: nothing to review, so no draft and no review page; the
                # caller tells the AI (or the panel) what to send instead
                d.status = "rejected"
                out.append(d)
                continue
            await self._supersede(d)
            await self.drafts.put(d)
            await self.registry.store.audit(
                actor="owner" if channel == "owner" else f"model:{conn_id}",
                action="draft.created",
                detail={"draft": d.id, "outcome": d.outcome, "channel": channel,
                        "detected_as": pub.get("detected_as"), "slots": sorted(refs)})
            out.append(d)
        return out

    async def _take_files(self, d: Draft, given: Sequence[Mapping[str, Any]], *,
                          keep: bool) -> None:
        """Match given files to what the entry reads (by local path, mount path or name;
        a ``/config/...`` path is taken as is). A file holding secrets goes to the vault
        when the values may be kept, else it is dropped and the owner adds it on review."""
        from selfmcp_core.connectors import runconf as RC

        needs = [n for n in d.inference.get("files") or [] if isinstance(n, Mapping)]
        for f in list(given)[:RC.MAX_FILES]:
            raw = str(f.get("path") or f.get("name") or "")
            content = f.get("content")
            path = RC.match_file(needs, raw) or (raw if raw.startswith(RC.FILES_DIR + "/")
                                                 else None)
            if path is None or not isinstance(content, str):
                d.file_notes.append(f"not used: {raw[:80] or 'a file without a path'} "
                                    "(the entry does not read it)")
                continue
            try:
                path = RC.check_path(path)
                RC.check_content(path, content)
            except RC.RunConfError as exc:
                d.file_notes.append(str(exc))
                continue
            found = RC.secret_values_in(content)
            for v in found:
                default_scrubber.add_secret(v)
            if found or f.get("secret"):
                if not keep or self.owner_items is None:
                    d.file_notes.append(f"{path} holds secrets and was not kept; the owner "
                                        "adds it on the review page")
                    continue
                d.file_refs[path] = await self.owner_items.add_owner_item(content)
            else:
                d.files = [x for x in d.files if x.get("path") != path]
                d.files.append({"path": path, "content": content})

    async def purge_unusable(self) -> int:
        """Pending drafts with nothing to install (made before ADR 0096) are dropped from
        the owner's list on start."""
        n = 0
        for d in await self.drafts.all():
            if d.status == "pending" and d.outcome != "draft":
                d.status = "rejected"
                await self.drafts.put(d)
                n += 1
        return n

    async def _supersede(self, new: Draft) -> None:
        """A new draft for the same connector replaces older pending ones (ADR 0096): the
        owner never has to reject an empty first try by hand."""
        mid = (new.manifest or {}).get("id")
        if not mid or new.outcome != "draft":
            return
        for old in await self.drafts.all():
            if old.status == "pending" and old.id != new.id \
                    and (old.manifest or {}).get("id") == mid:
                old.status = "rejected"
                await self.drafts.put(old)
                await self.registry.store.audit(actor="system", action="draft.superseded",
                                                detail={"draft": old.id, "by": new.id})

    def runnable(self, inference: Mapping[str, Any]) -> bool:
        """False when the drafted source needs the connector runtime and this server has
        none (and the registry enforces it)."""
        draft = inference.get("draft")
        kind = ((draft or {}).get("source") or {}).get("kind") if isinstance(
            draft, Mapping) else None
        reg = self.registry
        return not getattr(reg, "runtime_required", False) or reg.can_run(kind)

    async def _check_quota(self, conn_id: str | None) -> None:
        since = self.clock.now() - timedelta(hours=1)
        n = sum(1 for d in await self.drafts.all()
                if d.channel == "model" and d.connection_id == conn_id
                and datetime.fromisoformat(d.created_at) >= since)
        if n >= MODEL_DRAFTS_PER_HOUR:
            raise QuotaExceeded(f"connect drafts are limited to {MODEL_DRAFTS_PER_HOUR} per "
                                "hour per connection; try again later")

    # ---- owner review (the only place probes run)
    async def review(self, draft_id: str, *, owner: bool) -> Draft:
        if not owner:
            raise ConnectorError("only the owner can open a review")
        d = await self._pending(draft_id)
        if self.prober is not None and not d.probes:
            for hint in d.inference.get("review_probes") or []:
                try:
                    res = await self.prober.probe(str(hint))
                    d.probes[str(hint)] = default_scrubber.scrub_obj(dict(res))
                except Exception as exc:  # a failed probe is shown, not fatal
                    d.probes[str(hint)] = {"error": default_scrubber.scrub(
                        f"{type(exc).__name__}: {exc}")[:300]}
            await self.drafts.put(d)
        return d

    def summary(self, d: Draft) -> dict[str, Any]:
        """Plain-language review data (CLI prints it as JSON; panel in M3)."""
        m = d.manifest or {}
        return {
            "draft": d.id, "status": d.status, "outcome": d.outcome,
            "channel": d.channel, "reason": d.inference.get("reason"),
            "id": m.get("id"), "title": m.get("title"),
            "source": (m.get("source") or {}).get("kind"),
            "publisher": f"claimed by the package, not verified: "
                         f"{_publisher(m, self.registry)}",
            "effects": m.get("effects") or "every tool is send until reviewed",
            "egress": (m.get("network") or {}).get("egress", "none"),
            "run": m.get("run") or {"mode": "on_demand"},
            "secret_slots": [{"slot": s.get("slot"), "dropped": s.get("dropped"),
                              "origin": s.get("origin"),
                              "prefilled": s.get("slot") in d.secret_refs}
                             for s in d.inference.get("secrets") or []],
            "confidence": d.inference.get("confidence"),
            "probes": d.probes, "notes": d.inference.get("notes"),
        }

    async def reject(self, draft_id: str) -> Draft:
        d = await self._pending(draft_id)
        d.status = "rejected"
        await self.drafts.put(d)
        return d

    async def existing_diff(self, d: Draft) -> dict[str, Any] | None:
        """For the review page (ADR 0096): what installing this draft would change in an
        installed connector of the same id, or None when it is a fresh install."""
        from selfmcp_server.connectors.registry import manifest_diff

        mid = (d.manifest or {}).get("id")
        conn = await self.registry.connector(str(mid)) if mid else None
        if conn is None or not [i for i in await self.registry.instances(connector_id=conn.id)
                                if i.state != "removed"]:
            return None
        return manifest_diff(conn.manifest_json, d.manifest or {})

    async def _pin(self, d: Draft) -> None:
        """A package pasted without a version: look the current one up and pin it; README
        env names become optional secret slots (ADR 0096). Saved on the draft."""
        src = (d.manifest or {}).get("source") or {}
        if self.lookup is None or src.get("kind") not in ("npm", "pypi") \
                or not src.get("identifier"):
            return
        pinned = bool(src.get("version"))
        if pinned and not generic_description((d.manifest or {}).get("description")):
            return
        try:
            meta = await self.lookup(src["kind"], src["identifier"])
        except Exception as exc:
            if pinned:  # only the description was wanted (ADR 0098)
                return
            raise ConnectorError(f"could not look up the current version of "
                                 f"{src['identifier']} ({type(exc).__name__}); paste it "
                                 "with a version") from None
        man = dict(d.manifest or {})
        if meta.summary and generic_description(man.get("description")):
            old, man["description"] = man.get("description"), meta.summary
            try:
                self._parse(man)
            except Exception:  # odd characters: keep the placeholder
                man["description"] = old
        if pinned:
            d.inference = {**d.inference, "draft": man}
            await self.drafts.put(d)
            return
        if not meta.version:
            raise ConnectorError(f"{src['identifier']} has no published version")
        man["source"] = {**src, "version": meta.version}
        have = {str(x.get("env")) for x in man.get("secrets") or [] if isinstance(x, Mapping)}
        extra = [{"name": e.lower(), "label": e, "inject": "env", "env": e, "required": False,
                  "description": "Mentioned in the package README; optional."}
                 for e in meta.env_hints if e not in have
                 and e.lower() not in {str(x.get("name")) for x in man.get("secrets") or []
                                       if isinstance(x, Mapping)}]
        if extra:
            man["secrets"] = [*(man.get("secrets") or []), *extra]
        d.inference = {**d.inference, "draft": man}
        await self.drafts.put(d)

    async def approve(self, draft_id: str, *, namespace: str | None = None,
                      choices: ReviewChoices | None = None,
                      config: Mapping[str, Any] | None = None,
                      replace: bool = False,
                      files: Sequence[Mapping[str, Any]] | None = None) -> InstanceRecord:
        """Owner pressed Install (or Update, ``replace``: the connector is installed
        already and this draft replaces its manifest in place, ADR 0096). Trust comes
        from the observed origin, never the draft."""
        d = await self._pending(draft_id)
        if d.outcome == NO_RUNTIME or (d.outcome == "draft" and not self.runnable(
                d.inference)):
            raise NoRuntime(NO_RUNTIME_TEXT)
        if d.outcome != "draft" or d.manifest is None:
            raise ConnectorError(f"draft {d.id} is not installable ({d.outcome})")
        await self._pin(d)
        manifest = self._parse(d.manifest)
        cat = d.inference.get("catalog_id")
        kind: OriginKind = "catalog" if cat else _ORIGIN_BY_DETECTED.get(
            str(d.inference.get("detected_as")), "paste")
        origin = SourceOrigin(kind=kind, path=str(cat) if cat else None, channel=d.channel)
        if replace:
            inst = await self.registry.replace(manifest, origin=origin, review=choices)
        else:
            inst = await self.registry.install(manifest, origin=origin, namespace=namespace,
                                               config=config, review=choices)
        if d.secret_refs and self.owner_items is not None:
            for slot, ref in d.secret_refs.items():
                await self.owner_items.bind_existing(inst.id, slot, ref)
            inst = await self.registry.mark_configured(inst.id) \
                if inst.state == "needs_config" else inst
        inst = await self._install_files(inst, d, files or ())
        d.status, d.instance_id = "approved", inst.id
        await self.drafts.put(d)
        return inst

    async def _install_files(self, inst: InstanceRecord, d: Draft,
                             given: Sequence[Mapping[str, Any]]) -> InstanceRecord:
        """The draft's files and the ones given now (review page) become the instance's
        config files (ADR 0100); secret ones are bound from the vault. Then the MCP is
        (re)started with them."""
        from selfmcp_server.connectors.runsettings import Change, RunSettings

        by_path = {str(f["path"]): dict(f) for f in d.files}
        refs = dict(d.file_refs)
        for f in given:
            p = str(f.get("path") or "")
            by_path[p] = dict(f)
            refs.pop(p, None)
        if not by_path and not refs:
            return inst
        rs = RunSettings(self.registry)
        try:
            inst = await rs.apply(inst.id, Change(files=list(by_path.values())),
                                  restart=False)
            if refs:
                inst = await rs.bind_file_refs(inst.id, refs, self.owner_items)
        except ConnectorError as exc:
            return await self.registry.set_state(inst.id, "error", reason=str(exc)[:300]) \
                if inst.state != "error" else inst
        return await rs._restart(inst.id, "owner")

    async def _pending(self, draft_id: str) -> Draft:
        d = await self.drafts.get(draft_id)
        if d is None or d.status != "pending":
            raise ConnectorError("no pending draft with that id")
        if self.clock.now() - datetime.fromisoformat(d.created_at) > DRAFT_TTL:
            raise ConnectorError("this draft expired; paste it again")
        return d


def channel_of(principal: Principal | None) -> InputChannel:
    """Anything arriving through an MCP credential is the model channel."""
    return "model" if principal is not None else "owner"


__all__: Sequence[str] = ("Draft", "DraftStore", "FileDraftStore", "MemoryDraftStore",
                          "ReviewBackend", "channel_of")


def _publisher(manifest: Mapping[str, Any], registry: Any) -> str:
    pub = manifest.get("publisher")
    name = pub.get("name") if isinstance(pub, Mapping) else None
    if not name:
        return "unknown"
    safe = policy.safe_publisher(str(name),
                                 server_hosts=getattr(registry, "server_hosts", ()))
    return safe or "name refused (looks like core wording)"

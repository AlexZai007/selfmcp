"""Connector registry: connector vs instance, lifecycle, pinning, update proposals
(ARCH §4.1, §4.2a, §4.4, §4.4a; ADR 0017, ADR 0020 #2/#5/#8/#35/#36).

Implements ``contracts.connectors.ConnectorRegistry``. Trust comes only from
``derive_trust(origin, release_digests)`` (WS-C1); a manifest carrying any trust key is
rejected. The approved manifest is stored once and never re-read from the artifact.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from selfmcp_core.connectors.manifest import is_trust_key
from selfmcp_core.contracts.connectors import (
    BudgetExceeded,
    ConnectorError,
    ConnectorManifest,
    ConnectorRecord,
    InstanceLimit,
    InstanceRecord,
    ManifestRejected,
    QuotaExceeded,
    SecretSink,
    SourceOrigin,
    UpdateProposal,
    is_reserved_tool,
)
from selfmcp_core.contracts.tools import ToolDef
from selfmcp_core.contracts.types import InstanceState, RunMode, Trust
from selfmcp_core.scrub import default_scrubber
from selfmcp_server.connectors import policy
from selfmcp_server.connectors.ports import DeriveTrust, Orchestrator
from selfmcp_server.connectors.states import SERVING, check_transition
from selfmcp_server.connectors.store import ConnectorStore

log = logging.getLogger(__name__)

ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
NS_RE = re.compile(r"^[a-z][a-z0-9_]{0,11}$")  # ARCH §4.13: <= 12 chars, e.g. box_work
TRUST_KEYS = frozenset({"trust", "first_party", "firstparty", "trusted", "verified",
                        "badge", "curated"})
REVIEW_KEY = "_review"  # owner review choices stored next to the approved manifest
# Instances whose installed artifact is not the approved one (pin mismatch) or whose
# install failed: {instance id: {"reason": ..., "digest": ...}}. Kept on the connector row,
# outside the manifest hash; a held instance never serves and never runs setup.
HOLD_KEY = "_hold"
CORE_KEYS = frozenset({REVIEW_KEY, HOLD_KEY})
HOLD_PIN, HOLD_INSTALL = "artifact_pin", "install_failed"
DEFAULT_MEMORY_MB = 160
INSTALL_QUEUE_MAX = 3  # ADR 0020 #36
TRASH_REASON = "volumes copied to server trash and verified"

ToolsChanged = Callable[[str], Awaitable[None]]  # connector id -> re-list its instances


# Source kinds the server runs itself: they need the connector runtime (orchestrator +
# runner images, compose profile ``connectors``). ``remote`` is someone else's server.
NEVER_INSTALLED_TEXT = (
    "it was added while running MCP packages was turned off, so its package was never "
    "installed. The owner installs it now: panel -> Setup -> this service -> Install now "
    "(or `selfmcp connector retry-install <id>`).")
NO_RUNTIME_TEXT = ("Running MCP packages (npm, PyPI, Docker, git or local sources) is turned "
                   "off on this server; remote URL MCPs still work. The owner can turn it "
                   "on by re-running the installer with connectors enabled.")


def needs_runtime(source_kind: object) -> bool:
    return str(source_kind or "") != "remote"


class NoRuntime(ConnectorError):
    """A package source on a server without the connector runtime (ADR 0095)."""

    code = "no_runtime"


class UpdatePending(ConnectorError):
    """The instance holds an artifact the owner has not approved (or failed to install)."""

    code = "update_pending"


@dataclass(frozen=True)
class ReviewChoices:
    """What the owner decided on the review screen (ARCH §4.14)."""

    accept_effects: bool = False  # take the manifest's effects for a non-curated source
    enable_hints: bool = False  # turn on tool hints proposed by a non-curated source


# ------------------------------------------------------------------ manifest helpers


def _plain(o: Any) -> Any:
    if hasattr(o, "model_dump"):
        return o.model_dump(mode="json", exclude_none=True)
    if is_dataclass(o) and not isinstance(o, type):
        return {f.name: _plain(getattr(o, f.name)) for f in fields(o)}
    if isinstance(o, Mapping):
        return {str(k): _plain(v) for k, v in o.items()}
    if isinstance(o, list | tuple | frozenset | set):
        return [_plain(v) for v in o]
    return o


def manifest_to_json(manifest: ConnectorManifest) -> dict[str, Any]:
    to_json = getattr(manifest, "to_json", None)
    out = to_json() if callable(to_json) else _plain(manifest)
    if not isinstance(out, dict):
        raise ManifestRejected("manifest does not serialise to an object")
    return cast(dict[str, Any], out)


def _find_trust_keys(mjson: Mapping[str, Any]) -> list[str]:
    """Trust claims at the top level or inside ``publisher`` (WS-C1 rejects unknown keys at
    parse; this is the registry's own check, so a claim can never reach a row)."""
    norm = {t.replace("_", "") for t in TRUST_KEYS}
    def claim(k: object) -> bool:
        return str(k).casefold().replace("_", "") in norm or is_trust_key(k)

    hits = [f"/{k}" for k in mjson if claim(k)]
    pub = mjson.get("publisher")
    if isinstance(pub, Mapping):
        hits += [f"/publisher/{k}" for k in pub if claim(k)]
    return hits


def manifest_hash(manifest_json: Mapping[str, Any]) -> str:
    body = {k: v for k, v in manifest_json.items() if k not in CORE_KEYS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def core_manifest_hash(manifest_json: Mapping[str, Any]) -> str:
    """``selfmcp_core.connectors.manifest_hash`` over the manifest's JSON form (the release
    builder hashes the shipped catalog manifests the same way)."""
    raw = json.dumps(manifest_json, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                     default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def memory_mb(manifest_json: Mapping[str, Any]) -> int:
    run = manifest_json.get("run") or {}
    limits = run.get("limits") or {} if isinstance(run, Mapping) else {}
    v = limits.get("memory_mb") if isinstance(limits, Mapping) else None
    return int(v) if isinstance(v, int | float) and v > 0 else DEFAULT_MEMORY_MB


def public_tools(tools: Iterable[ToolDef]) -> list[ToolDef]:
    """Drop reserved ``__*`` tools: never catalogued, never client-callable (#40)."""
    return [t for t in tools if not is_reserved_tool(t.name)]


def _scrub(text: str | None, cap: int = 2000) -> str | None:
    return default_scrubber.scrub(text)[:cap] if text else text


# ------------------------------------------------------------------ registry


class ConnectorService:
    """``ConnectorRegistry`` implementation (WS-C3)."""

    def __init__(self, store: ConnectorStore, *, derive_trust: DeriveTrust,
                 orchestrator: Orchestrator | None = None,
                 secret_sink: SecretSink | None = None,
                 service_budget_mb: int = 300,
                 on_tools_changed: ToolsChanged | None = None,
                 server_hosts: tuple[str, ...] = (),
                 runtime_required: bool = False) -> None:
        self.store = store
        # True in the server wiring: without an orchestrator, package sources are refused
        # up front instead of being installed as instances that can never run (ADR 0095).
        # Off by default so unit tests can install package manifests over fakes.
        self.runtime_required = runtime_required
        self._derive_trust = derive_trust
        self.orchestrator = orchestrator
        self.secret_sink = secret_sink
        self.service_budget_mb = service_budget_mb
        self._on_tools_changed = on_tools_changed
        self.server_hosts = server_hosts

    # ---- connector runtime (ADR 0095)
    @property
    def runtime_available(self) -> bool:
        """Can this server run package sources (an orchestrator is wired)?"""
        return self.orchestrator is not None

    def can_run(self, source_kind: object) -> bool:
        return not needs_runtime(source_kind) or self.runtime_available

    def never_installed(self, conn: ConnectorRecord) -> bool:
        """A package connector added while running packages was off (ADR 0095): it has
        no installed artifact, so a runner cannot start it until the owner installs it."""
        return self.runtime_available and needs_runtime(conn.source_kind) \
            and conn.artifact_digest is None

    def check_runnable(self, source_kind: object) -> None:
        if self.runtime_required and not self.can_run(source_kind):
            raise NoRuntime(NO_RUNTIME_TEXT)

    # ---- connector rows
    def _check_manifest(self, manifest: ConnectorManifest,
                        mjson: Mapping[str, Any]) -> None:
        if not ID_RE.match(manifest.id) or is_reserved_tool(manifest.id):
            raise ManifestRejected("connector id must be a slug [a-z0-9-], max 40 chars")
        hits = _find_trust_keys(mjson)
        if hits or getattr(manifest, "trust", None) is not None:
            raise ManifestRejected(f"manifest claims trust ({', '.join(hits) or 'trust'}); "
                                   "trust is derived from the source")
        reserved = [s.name for s in manifest.secrets if is_reserved_tool(s.name)]
        if reserved:
            raise ManifestRejected(f"reserved slot names: {reserved}")

    async def install(self, manifest: ConnectorManifest, *, origin: SourceOrigin,
                      namespace: str | None = None,
                      config: Mapping[str, Any] | None = None,
                      title: str | None = None,
                      review: ReviewChoices | None = None,
                      actor: str = "owner") -> InstanceRecord:
        self.check_runnable(manifest.source.kind)
        mjson = manifest_to_json(manifest)
        self._check_manifest(manifest, mjson)
        # Core computes the manifest hash itself: a caller-supplied one is never trusted.
        origin = replace(origin, manifest_hash=core_manifest_hash(mjson))
        trust: Trust = self._derive_trust(origin)
        mjson[REVIEW_KEY] = {"accept_effects": bool(review and review.accept_effects),
                             "enable_hints": bool(review and review.enable_hints),
                             "origin": origin.kind, "channel": origin.channel}
        mhash = manifest_hash(mjson)
        existing = await self.store.get_connector(manifest.id)
        if existing is not None:
            if existing.manifest_hash != mhash or (
                    origin.digest is not None and existing.artifact_digest != origin.digest):
                raise ConnectorError(f"{manifest.id} is already installed with a different "
                                     "manifest or artifact; changes go through an update "
                                     "proposal")
        else:
            rec = ConnectorRecord(id=manifest.id, trust=trust,
                                  source_kind=manifest.source.kind, manifest_hash=mhash,
                                  artifact_digest=origin.digest,
                                  catalog_id=origin.path if origin.kind == "catalog" else None,
                                  manifest_json=mjson)
            await self.store.put_connector(rec)
            await self.store.audit(actor=actor, action="connector.installed",
                                   connector_id=manifest.id,
                                   detail={"trust": trust, "source": manifest.source.kind,
                                           "origin": origin.kind, "manifest_hash": mhash,
                                           "artifact_digest": origin.digest})
        ns = namespace or manifest.id.replace("-", "_")[:12]
        return await self.add_instance(manifest.id, namespace=ns, title=title, config=config,
                                       actor=actor)

    async def add_instance(self, connector_id: str, *, namespace: str,
                           title: str | None = None,
                           config: Mapping[str, Any] | None = None,
                           actor: str = "owner") -> InstanceRecord:
        conn = await self.store.get_connector(connector_id)
        if conn is None:
            raise ConnectorError(f"unknown connector {connector_id}")
        mj = conn.manifest_json
        self.check_runnable(conn.source_kind)
        if not NS_RE.match(namespace):
            raise ConnectorError("namespace must be 1-12 chars [a-z0-9_], starting with a "
                                 "letter")
        live = [i for i in await self.store.instances(connector_id=connector_id)
                if i.state != "removed"]
        if mj.get("instances", "single") == "single" and live:
            raise InstanceLimit(f"{connector_id} allows one instance ({live[0].ns} exists)")
        if await self.store.ns_taken(namespace):
            if any(i.ns == namespace and i.state == "removed"
                   for i in await self.store.instances()):
                raise ConnectorError(f"namespace {namespace} is still used by a removed "
                                     "instance (kept for its audit trail); pick another "
                                     "with --ns")
            raise ConnectorError(f"namespace {namespace} is taken")
        everything = [i for i in await self.store.instances() if i.state != "removed"]
        if sum(1 for i in everything if i.state == "installing") >= INSTALL_QUEUE_MAX:
            raise QuotaExceeded(f"install queue is full ({INSTALL_QUEUE_MAX} installs "
                                "running); try again when one finishes")
        run_mode = cast(RunMode, (mj.get("run") or {}).get("mode", "on_demand"))
        if run_mode == "service":
            await self._check_budget(memory_mb(mj))
        inst = InstanceRecord(id=f"u_{namespace}", connector_id=connector_id, ns=namespace,
                              title=self._safe_title(title or mj.get("title"), namespace),
                              state="installing", trust=conn.trust,
                              config=dict(config or {}))
        await self.store.put_instance(inst, run_mode=run_mode)
        await self.store.audit(actor=actor, action="instance.added",
                               connector_id=connector_id, upstream_id=inst.id,
                               detail={"ns": namespace, "run_mode": run_mode})
        return await self._finish_install(inst, conn)

    def _safe_title(self, title: Any, namespace: str) -> str:
        """Titles are drawn in core frames, setup links and notifications, so a manifest
        title goes through the same block list as setup text (ADR 0020 #17); a refused
        title falls back to the namespace."""
        text = str(title or "")[:80]
        try:
            policy.check_setup_text(text, server_hosts=self.server_hosts)
        except policy.SetupTextRejected:
            return namespace
        return text or namespace

    async def _check_budget(self, need_mb: int, *, exclude_connector: str | None = None,
                            ) -> None:
        used = 0
        for i in await self.store.instances():
            if i.state in ("removed", "error") or await self.store.run_mode(i.id) != "service":
                continue
            if exclude_connector is not None and i.connector_id == exclude_connector:
                continue
            c = await self.store.get_connector(i.connector_id)
            used += memory_mb(c.manifest_json) if c else DEFAULT_MEMORY_MB
        if used + need_mb > self.service_budget_mb:
            raise BudgetExceeded(f"service budget exceeded: {used} MB in use + {need_mb} MB "
                                 f"needed > {self.service_budget_mb} MB "
                                 "(SELFMCP_SERVICE_BUDGET_MB)")

    async def bound_slots(self, instance_id: str) -> frozenset[str]:
        get = getattr(self.secret_sink, "bindings", None)
        if get is None:
            return frozenset()
        return frozenset(await get(instance_id))

    async def missing_setup(self, inst: InstanceRecord,
                            conn: ConnectorRecord) -> tuple[list[str], list[str]]:
        """Required config keys without a value and required input slots without a bound
        item. Required slots are always collected, whatever the auth kind (#6)."""
        mj = conn.manifest_json
        cfg = effective_config(mj, inst.config)
        schema = mj.get("config") if isinstance(mj.get("config"), Mapping) else {}
        req_cfg = [str(k) for k in (schema or {}).get("required") or []]
        missing_cfg = [k for k in req_cfg if cfg.get(k) in (None, "")]
        bound = await self.bound_slots(inst.id)
        missing_slots = [n for n in input_slots(mj, required_only=True) if n not in bound]
        return missing_cfg, missing_slots

    async def _next_state(self, conn: ConnectorRecord, inst: InstanceRecord) -> InstanceState:
        missing_cfg, missing_slots = await self.missing_setup(inst, conn)
        if missing_cfg or missing_slots:
            return "needs_config"
        if select_auth(conn.manifest_json, effective_config(conn.manifest_json, inst.config)) \
                == "interactive":
            return "authenticating"
        return "ready"

    async def _finish_install(self, inst: InstanceRecord,
                              conn: ConnectorRecord) -> InstanceRecord:
        if self.orchestrator is not None and conn.source_kind != "remote":
            try:
                built = await self.orchestrator.install(inst.id, conn.manifest_json)
            except Exception as exc:
                await self._set_hold(conn.id, inst.id, {"reason": HOLD_INSTALL})
                return await self.set_state(inst.id, "error",
                                            reason=f"install failed: {type(exc).__name__}: "
                                                   f"{exc}")
            if conn.artifact_digest is None:
                conn = ConnectorRecord(**{**_asdict(conn), "artifact_digest": built})
                await self.store.put_connector(conn)
            elif built != conn.artifact_digest:
                await self._set_hold(conn.id, inst.id, {"reason": HOLD_PIN, "digest": built})
                await self.propose_update(conn.id, to_digest=built,
                                          diff={"artifact": {"from": conn.artifact_digest,
                                                             "to": built}})
                return await self.set_state(inst.id, "error",
                                            reason="artifact differs from the approved pin; "
                                                   "an update proposal waits for the owner")
        return await self.mark_configured(inst.id)

    async def mark_configured(self, instance_id: str) -> InstanceRecord:
        """Move to the next state once config/slots/auth are in place."""
        inst = await self._inst(instance_id)
        conn = await self._conn(inst.connector_id)
        nxt = await self._next_state(conn, inst)
        return await self.activate(instance_id) if nxt == "ready" else \
            await self.set_state(instance_id, nxt)

    async def activate(self, instance_id: str) -> InstanceRecord:
        """Setup done: ``ready`` (on-demand) or start and ``running`` (service). Refused
        while the instance is held (unapproved artifact or failed install)."""
        if await self.hold(instance_id) is not None:
            raise UpdatePending("an update waits for the owner's approval")
        mode = await self.store.run_mode(instance_id) or "on_demand"
        if mode == "service" and self.orchestrator is not None:
            try:
                await self.orchestrator.start(instance_id, run_mode=mode)
            except Exception as exc:
                return await self.set_state(instance_id, "error",
                                            reason=f"start failed: {type(exc).__name__}: {exc}")
            return await self.set_state(instance_id, "running")
        return await self.set_state(instance_id, "ready")

    # ---- reads
    async def connector(self, connector_id: str) -> ConnectorRecord | None:
        return await self.store.get_connector(connector_id)

    async def instance(self, instance_id: str) -> InstanceRecord | None:
        return await self.store.get_instance(instance_id)

    async def instances(self, *, connector_id: str | None = None) -> Sequence[InstanceRecord]:
        return await self.store.instances(connector_id=connector_id)

    async def _inst(self, instance_id: str) -> InstanceRecord:
        inst = await self.store.get_instance(instance_id)
        if inst is None:
            raise ConnectorError(f"unknown instance {instance_id}")
        return inst

    async def _conn(self, connector_id: str) -> ConnectorRecord:
        conn = await self.store.get_connector(connector_id)
        if conn is None:
            raise ConnectorError(f"unknown connector {connector_id}")
        return conn

    async def manifest_json(self, instance_id: str) -> Mapping[str, Any]:
        inst = await self._inst(instance_id)
        return (await self._conn(inst.connector_id)).manifest_json

    # ---- hold marker (pin mismatch / failed install)
    async def hold(self, instance_id: str) -> Mapping[str, Any] | None:
        inst = await self.store.get_instance(instance_id)
        if inst is None:
            return None
        conn = await self.store.get_connector(inst.connector_id)
        held = (conn.manifest_json.get(HOLD_KEY) or {}) if conn is not None else {}
        got = held.get(instance_id) if isinstance(held, Mapping) else None
        return got if isinstance(got, Mapping) else None

    async def _set_hold(self, connector_id: str, instance_id: str,
                        value: Mapping[str, Any] | None) -> None:
        conn = await self._conn(connector_id)
        mj = dict(conn.manifest_json)
        held = dict(mj.get(HOLD_KEY) or {})
        if value is None:
            if instance_id not in held:
                return
            held.pop(instance_id)
        else:
            held[instance_id] = dict(value)
        if held:
            mj[HOLD_KEY] = held
        else:
            mj.pop(HOLD_KEY, None)
        await self.store.put_connector(ConnectorRecord(**{**_asdict(conn), "manifest_json": mj}))
        await self.store.audit(actor="system", action="instance.hold" if value else
                               "instance.unhold", connector_id=connector_id,
                               upstream_id=instance_id, detail=dict(value or {}))

    async def retry_install(self, instance_id: str, *, actor: str = "owner") -> InstanceRecord:
        """Owner action for a held instance: build again. A digest that still differs from
        the pin holds it again behind a fresh update proposal."""
        inst = await self._inst(instance_id)
        if await self.hold(instance_id) is None and inst.state != "error" \
                and not self.never_installed(await self._conn(inst.connector_id)):
            raise ConnectorError(f"{instance_id} is not waiting for a reinstall")
        await self._set_hold(inst.connector_id, instance_id, None)
        await self.set_state(instance_id, "installing", actor=actor)
        return await self._finish_install(await self._inst(instance_id),
                                          await self._conn(inst.connector_id))

    async def effective_effects(self, connector_id: str) -> dict[str, list[str]]:
        c = await self._conn(connector_id)
        rv = c.manifest_json.get(REVIEW_KEY) or {}
        return policy.effects_for(c.trust, c.manifest_json.get("effects"),
                                  owner_accepted=bool(rv.get("accept_effects")))

    async def effective_hints(self, connector_id: str) -> dict[str, dict[str, Any]]:
        c = await self._conn(connector_id)
        rv = c.manifest_json.get(REVIEW_KEY) or {}
        return policy.hints_for(c.trust, c.manifest_json.get("tool_hints"),
                                owner_enabled=bool(rv.get("enable_hints")))

    # ---- state
    async def set_state(self, instance_id: str, state: InstanceState, *,
                        reason: str | None = None, actor: str = "system") -> InstanceRecord:
        inst = await self._inst(instance_id)
        check_transition(inst.state, state)
        if state not in ("error", "removed", "installing") \
                and await self.hold(instance_id) is not None:
            raise UpdatePending("an update waits for the owner's approval")
        msg = _scrub(reason)
        out = await self.store.update_instance(instance_id, state=state, last_error=msg)
        await self.store.audit(actor=actor, action="instance.state",
                               connector_id=inst.connector_id, upstream_id=instance_id,
                               detail={"from": inst.state, "to": state, "reason": msg})
        if (inst.state in SERVING) != (state in SERVING):
            await self._tools_changed(inst.connector_id)  # tools appear / disappear
        return out

    async def set_account_label(self, instance_id: str, label: str | None) -> None:
        await self.store.update_instance(instance_id, account_label=_scrub(label, 200))

    async def remove(self, instance_id: str, *, actor: str = "owner") -> None:
        """Stop, copy volumes to server trash + verify, unbind secrets, then ``removed``.
        Nothing is deleted outright (ARCH §4.1, ADR 0020 #35)."""
        inst = await self._inst(instance_id)
        if inst.state == "removed":
            return
        trash: str | None = None
        if self.orchestrator is not None:
            await self.orchestrator.stop(instance_id)
            try:
                trash = await self.orchestrator.trash_volumes(instance_id)
            except Exception as exc:
                await self.set_state(instance_id, "error",
                                     reason=f"remove stopped: volume copy not verified "
                                            f"({type(exc).__name__}); nothing was deleted")
                raise
        unbound = await self.secret_sink.unbind(instance_id) if self.secret_sink else 0
        await self._set_hold(inst.connector_id, instance_id, None)
        await self.store.update_instance(instance_id, state="removed", last_error=None)
        await self.store.audit(actor=actor, action="instance.removed",
                               connector_id=inst.connector_id, upstream_id=instance_id,
                               detail={"trash": trash, "secrets_unbound": unbound,
                                       "note": TRASH_REASON if trash else "no volumes"})
        await self._tools_changed(inst.connector_id)

    # ---- update proposals (ARCH §4.4)
    async def propose_update(self, connector_id: str, *, to_digest: str,
                             manifest: ConnectorManifest | None = None,
                             diff: Mapping[str, Any] | None = None,
                             ) -> UpdateProposal | None:
        """Record an artifact/manifest/tool-definition change. Nothing changes until the
        owner approves; returns None when there is nothing to propose."""
        conn = await self._conn(connector_id)
        body: dict[str, Any] = dict(diff or {})
        if manifest is not None:
            new = manifest_to_json(manifest)
            self._check_manifest(manifest, new)
            if manifest.id != connector_id:
                raise ManifestRejected("an update cannot change the connector id")
            try:
                policy.check_setup_text(str(new.get("title") or ""),
                                        server_hosts=self.server_hosts)
            except policy.SetupTextRejected as exc:
                raise ManifestRejected(f"manifest title refused: {exc}") from None
            new.pop(HOLD_KEY, None)
            new[REVIEW_KEY] = conn.manifest_json.get(REVIEW_KEY, {})
            old = conn.manifest_json
            changed = sorted(k for k in set(old) | set(new)
                             if k not in CORE_KEYS and old.get(k) != new.get(k))
            if changed:
                body["manifest"] = {"changed_keys": changed, "new": new,
                                    "from_hash": conn.manifest_hash,
                                    "to_hash": manifest_hash(new)}
        if to_digest == conn.artifact_digest and not body:
            return None
        for p in await self.store.updates(connector_id=connector_id, status="pending"):
            await self.store.set_update_status(p.id, "superseded", "system")
        prop = UpdateProposal(id=uuid.uuid4(), connector_id=connector_id,
                              from_digest=conn.artifact_digest, to_digest=to_digest,
                              diff=body)
        await self.store.add_update(prop)
        await self.store.audit(actor="system", action="update.proposed",
                               connector_id=connector_id,
                               detail={"id": str(prop.id), "from": conn.artifact_digest,
                                       "to": to_digest, "keys": sorted(body)})
        return prop

    async def decide_update(self, update_id: uuid.UUID, *, approve: bool,
                            actor: str = "owner") -> UpdateProposal:
        prop = await self.store.get_update(update_id)
        if prop is None or prop.status != "pending":
            raise ConnectorError("no pending update proposal with that id")
        if not approve:
            await self.store.set_update_status(update_id, "rejected", actor)
            await self.store.audit(actor=actor, action="update.rejected",
                                   connector_id=prop.connector_id,
                                   detail={"id": str(update_id)})
            return (await self.store.get_update(update_id)) or prop
        conn = await self._conn(prop.connector_id)
        old_mj = conn.manifest_json
        mj = dict(old_mj)
        man = prop.diff.get("manifest")
        if isinstance(man, Mapping) and isinstance(man.get("new"), Mapping):
            mj = dict(man["new"])
            if HOLD_KEY in old_mj:
                mj[HOLD_KEY] = old_mj[HOLD_KEY]
            else:
                mj.pop(HOLD_KEY, None)
        live = [i for i in await self.store.instances(connector_id=conn.id)
                if i.state not in ("removed", "error")]
        svc = [i for i in live if await self.store.run_mode(i.id) == "service"]
        if svc and memory_mb(mj) > memory_mb(old_mj):
            # the approved limits must still fit next to every other service (ARCH §4.7)
            await self._check_budget(memory_mb(mj) * len(svc), exclude_connector=conn.id)
        new = ConnectorRecord(id=conn.id, trust=conn.trust, source_kind=conn.source_kind,
                              manifest_hash=manifest_hash(mj), artifact_digest=prop.to_digest,
                              catalog_id=conn.catalog_id, manifest_json=mj)
        await self.store.put_connector(new)
        await self.store.set_update_status(update_id, "approved", actor)
        await self.store.audit(actor=actor, action="update.approved",
                               connector_id=conn.id,
                               detail={"id": str(update_id), "to": prop.to_digest})
        for inst in await self.store.instances(connector_id=conn.id):
            held = await self.hold(inst.id)
            if held is not None:
                if held.get("reason") == HOLD_INSTALL or held.get("digest") == prop.to_digest:
                    await self._set_hold(conn.id, inst.id, None)
                    await self.set_state(inst.id, "installing")
                    await self._finish_install(await self._inst(inst.id),
                                               await self._conn(conn.id))
                continue  # held for another artifact: stays held
            await self._recheck(inst, old_mj, mj)
        await self._tools_changed(conn.id)
        return (await self.store.get_update(update_id)) or prop

    async def _recheck(self, inst: InstanceRecord, old_mj: Mapping[str, Any],
                       new_mj: Mapping[str, Any]) -> None:
        """After an approved update a live instance must still meet the new manifest:
        required config/slots (#6) and the selected auth alternative."""
        if inst.state not in SERVING:
            return
        conn = await self._conn(inst.connector_id)
        missing_cfg, missing_slots = await self.missing_setup(inst, conn)
        new_auth = select_auth(new_mj, effective_config(new_mj, inst.config))
        old_auth = select_auth(old_mj, effective_config(old_mj, inst.config))
        nxt: InstanceState | None = None
        if missing_cfg or missing_slots:
            nxt = "needs_config"
        elif new_auth != old_auth and new_auth == "interactive":
            nxt = "authenticating"
        if nxt is None:
            return
        if inst.state == "running" and self.orchestrator is not None:
            await self.orchestrator.stop(inst.id)
        await self.set_state(inst.id, nxt, reason="the approved update needs setup again")

    async def _tools_changed(self, connector_id: str) -> None:
        if self._on_tools_changed is not None:
            await self._on_tools_changed(connector_id)


def select_auth(manifest_json: Mapping[str, Any], config: Mapping[str, Any]) -> str:
    """First ``auth`` alternative whose ``when`` matches config (ARCH §4.6)."""
    for alt in manifest_json.get("auth") or [{"kind": "none"}]:
        if not isinstance(alt, Mapping):
            continue
        when = alt.get("when") or {}
        ok = True
        for key, want in (when.items() if isinstance(when, Mapping) else ()):
            have = config.get(str(key).removeprefix("config."))
            ok = ok and (have in want if isinstance(want, list) else have == want)
        if ok:
            return str(alt.get("kind", "none"))
    return "none"


def effective_config(manifest_json: Mapping[str, Any],
                     config: Mapping[str, Any]) -> dict[str, Any]:
    """Instance config over the manifest's ``config`` defaults."""
    schema = manifest_json.get("config")
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    out = {k: p["default"] for k, p in (props or {}).items()
           if isinstance(p, Mapping) and "default" in p}
    out.update(config)
    return out


def input_slots(manifest_json: Mapping[str, Any], *, required_only: bool = False) -> list[str]:
    return [str(s["name"]) for s in manifest_json.get("secrets") or []
            if isinstance(s, Mapping) and "name" in s and not s.get("output", False)
            and (not required_only or s.get("required", True))]


def output_slot_names(manifest_json: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(str(s["name"]) for s in manifest_json.get("secrets") or []
                     if isinstance(s, Mapping) and "name" in s and s.get("output", False))


def _asdict(rec: ConnectorRecord) -> dict[str, Any]:
    return {f.name: getattr(rec, f.name) for f in fields(rec)}


if TYPE_CHECKING:  # static conformance (mypy)
    from selfmcp_core.contracts.connectors import ConnectorRegistry

    _r: ConnectorRegistry = ConnectorService(cast(ConnectorStore, None),
                                             derive_trust=cast(DeriveTrust, None))

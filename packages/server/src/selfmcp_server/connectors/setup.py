"""``__setup`` driver (ARCH §4.6, ADR 0017 #3, ADR 0020 #6/#17/#18/#19/#21).

Core drives a connector's multi-step setup and re-validates every result the (untrusted)
bridge returns: strict shape (``parse_setup_result``), block list on every visible string,
``help_hosts`` for help links, sensitive steps only when the selected auth alternative is
``interactive``, secret output keys only from declared output slots, written into fresh
core-created items. Answers are registered with the instance scrubber before they are
passed on, passed to ``__setup`` once, and never stored or logged.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.connectors import (
    ConnectorError,
    SecretSink,
    SetupResult,
    SetupStep,
    is_reserved_tool,
    parse_setup_result,
)
from selfmcp_server.connectors import policy
from selfmcp_server.connectors.ports import setup_session_id
from selfmcp_server.connectors.registry import (
    ConnectorService,
    UpdatePending,
    effective_config,
    select_auth,
)
from selfmcp_server.connectors.secrets import InstanceScrubber

log = logging.getLogger(__name__)

SESSION_TTL = timedelta(minutes=30)
MAX_ANSWER_CHARS = 4096
MAX_OUTPUT_CHARS = 16 * 1024
SETUP_STATES = frozenset({"needs_config", "authenticating", "auth_required", "error"})
HELD_TEXT = ("unavailable: an update waits for the owner's approval "
             "(selfmcp connector updates)")
GENERIC_REFUSAL = ("Setup was stopped: the connector asked for something SelfMCP does not "
                   "allow on this page.")


class SetupCaller(Protocol):
    async def call_reserved(self, instance_id: str, tool: str,
                            arguments: Mapping[str, Any]) -> Any: ...


class SetupRefused(ConnectorError):
    code = "setup_refused"


class SetupUnavailable(ConnectorError):
    code = "setup_unavailable"


Phase = Literal["config", "step", "done", "error"]


@dataclass(frozen=True)
class ConfigField:
    name: str
    title: str
    type: str
    enum: list[str]
    required: bool
    value: Any
    help_host: str | None = None


@dataclass(frozen=True)
class SlotField:
    name: str
    label: str
    required: bool
    bound: bool


@dataclass(frozen=True)
class ConfigForm:
    fields: list[ConfigField]
    secrets: list[SlotField]


def _help_host(prop: Mapping[str, Any], mj: Mapping[str, Any]) -> str | None:
    url = prop.get("x-help-url")
    if not isinstance(url, str):
        return None
    try:
        return policy.check_help_url(url, mj.get("help_hosts") or ())
    except policy.SetupTextRejected:
        return None  # an off-list help link is simply not shown on the core form


def _coerce(f: ConfigField, raw: Any) -> Any:
    if f.enum and str(raw) not in f.enum:
        raise ValueError(f"{f.title}: pick one of the listed values")
    if f.type == "integer":
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{f.title}: must be a whole number") from None
    if f.type == "number":
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{f.title}: must be a number") from None
    if f.type == "boolean":
        return raw is True or str(raw).lower() in ("1", "true", "on", "yes")
    if f.type == "array":
        items = raw if isinstance(raw, list) else str(raw).split(",")
        return [str(x).strip() for x in items if str(x).strip()]
    if not isinstance(raw, str) or len(raw) > MAX_ANSWER_CHARS:
        raise ValueError(f"{f.title}: must be text")
    return raw


@dataclass
class SetupSession:
    id: str
    instance_id: str
    started_by: str  # principal id; only the owner may run setup
    started_client: str
    started_device: str
    started_at: datetime
    phase: Phase = "step"
    step: SetupStep | None = None
    retry_after_s: int | None = None
    message: str | None = None  # error text shown in the frame (scrubbed)
    help_hosts: dict[str, str] = field(default_factory=dict)  # field -> shown host


class SetupDriver:
    def __init__(self, registry: ConnectorService, caller: SetupCaller | None,
                 sink: SecretSink | None, scrubber: InstanceScrubber, *,
                 server_hosts: tuple[str, ...] = (), clock: Clock = system_clock) -> None:
        self.registry = registry
        self.caller = caller
        self.sink = sink
        self.scrubber = scrubber
        self.server_hosts = server_hosts
        self.clock = clock
        self._sessions: dict[str, SetupSession] = {}
        self._requests: dict[str, tuple[str, str, datetime]] = {}

    # ---- who asked for setup ("Started by <client> on <device> at <time>", #21)
    def note_request(self, instance_id: str, *, client: str, device: str) -> None:
        self._requests[instance_id] = (client[:80], device[:80], self.clock.now())

    def last_request(self, instance_id: str) -> tuple[str, str, datetime] | None:
        return self._requests.get(instance_id)

    # ---- sessions
    def session(self, session_id: str) -> SetupSession | None:
        s = self._sessions.get(session_id)
        if s is None or self.clock.now() - s.started_at > SESSION_TTL:
            self._sessions.pop(session_id, None)
            return None
        return s

    def active_for(self, instance_id: str) -> SetupSession | None:
        for s in list(self._sessions.values()):
            if s.instance_id == instance_id and self.session(s.id) is not None \
                    and s.phase not in ("done",):
                return s
        return None

    async def start(self, instance_id: str, *, principal: Principal | None,
                    client: str = "the panel", device: str = "unknown device",
                    ) -> SetupSession:
        """Begin (or restart) setup. Guests never get a setup flow (ADR 0020 #21)."""
        if principal is not None and not principal.is_owner:
            raise SetupUnavailable("unavailable")
        inst = await self.registry.instance(instance_id)
        if inst is None or inst.state not in SETUP_STATES:
            raise SetupUnavailable("this connector does not need setup")
        if await self.registry.hold(instance_id) is not None:
            # pin mismatch or failed install: the installed artifact is not approved, so
            # it never runs __setup (ARCH §4.4); the owner decides the update first
            raise SetupUnavailable(HELD_TEXT)
        sess = SetupSession(id=setup_session_id(), instance_id=instance_id,
                            started_by=principal.principal_id if principal else "owner",
                            started_client=client[:80], started_device=device[:80],
                            started_at=self.clock.now())
        self._sessions[sess.id] = sess
        if inst.state == "needs_config":
            sess.phase = "config"
            return sess
        if inst.state in ("auth_required", "error"):
            await self.registry.set_state(instance_id, "authenticating")
        return await self._call(sess, step=None, answers={})

    # ---- core-rendered config form (config properties + input secret slots, ARCH §4.5)
    async def config_form(self, instance_id: str) -> ConfigForm:
        inst = await self.registry.instance(instance_id)
        if inst is None:
            raise SetupUnavailable("unknown connector")
        mj = await self.registry.manifest_json(instance_id)
        schema = mj.get("config") if isinstance(mj.get("config"), Mapping) else {}
        props = (schema or {}).get("properties") or {}
        required = {str(k) for k in (schema or {}).get("required") or []}
        cfg = effective_config(mj, inst.config)
        fields_ = [ConfigField(name=str(k), title=str(p.get("title") or k),
                               type=str(p.get("type") or "string"),
                               enum=[str(x) for x in p.get("enum") or []],
                               required=str(k) in required, value=cfg.get(str(k)),
                               help_host=_help_host(p, mj))
                   for k, p in props.items() if isinstance(p, Mapping)]
        slots = [s for s in mj.get("secrets") or []
                 if isinstance(s, Mapping) and not s.get("output", False)]
        bound = await self.registry.bound_slots(instance_id)
        secrets_ = [SlotField(name=str(s["name"]), label=str(s.get("label") or s["name"]),
                              required=bool(s.get("required", True)),
                              bound=str(s["name"]) in bound) for s in slots]
        for text in [f.title for f in fields_] + [f.label for f in secrets_]:
            policy.check_setup_text(text, server_hosts=self.server_hosts)
        return ConfigForm(fields=fields_, secrets=secrets_)

    async def submit_config(self, session_id: str, config: Mapping[str, Any],
                            secrets: Mapping[str, str]) -> SetupSession:
        sess = self._live(session_id, "config")
        iid = sess.instance_id
        for v in secrets.values():
            if v:
                self.scrubber.add(iid, v)  # before anything else sees it
        form = await self.config_form(iid)
        types_ = {f.name: f for f in form.fields}
        clean: dict[str, Any] = {}
        try:
            for k, raw in config.items():
                f = types_.get(k)
                if f is None or raw in (None, ""):
                    continue  # undeclared keys are dropped
                clean[k] = _coerce(f, raw)
        except ValueError as exc:
            sess.message = str(exc)
            return sess
        slot_names = {s.name for s in form.secrets}
        bind = getattr(self.sink, "bind_input", None)
        given = {k: v for k, v in secrets.items() if k in slot_names and v}
        if given and bind is None:
            raise SetupUnavailable("no secret store for input slots")
        for name, value in given.items():
            await bind(iid, name, value)  # type: ignore[misc]
        inst = await self.registry.instance(iid)
        assert inst is not None
        merged = {**inst.config, **clean}
        await self.registry.store.update_instance(iid, config=merged)
        conn = await self.registry.connector(inst.connector_id)
        assert conn is not None
        missing_cfg, missing_slots = await self.registry.missing_setup(
            await self.registry._inst(iid), conn)
        await self.registry.store.audit(actor="owner", action="setup.config",
                                        connector_id=inst.connector_id, upstream_id=iid,
                                        detail={"config_keys": sorted(merged),
                                                "slots_bound": sorted(given)})
        if missing_cfg or missing_slots:
            sess.message = f"Missing: {', '.join(missing_cfg + missing_slots)}"
            return sess
        after = await self.registry.mark_configured(iid)
        if after.state == "authenticating":
            sess.phase = "step"
            sess.message = None
            return await self._call(sess, step=None, answers={})
        sess.phase = "done" if after.state in ("ready", "running") else "error"
        sess.message = None if sess.phase == "done" else after.last_error
        return sess

    # ---- connector-driven steps
    async def submit(self, session_id: str, answers: Mapping[str, Any]) -> SetupSession:
        sess = self._live(session_id, "step")
        step = sess.step
        if step is None:
            raise SetupRefused("no step is waiting for an answer")
        props = step.schema.get("properties") or {}
        clean: dict[str, Any] = {}
        for k, v in answers.items():
            if k not in props:
                continue  # never forward fields the step did not ask for
            if not isinstance(v, str | int | float | bool) or len(str(v)) > MAX_ANSWER_CHARS:
                raise SetupRefused(f"answer {k!r} is not a plain value")
            if isinstance(v, str):
                self.scrubber.add(sess.instance_id, v)  # before it goes anywhere
            clean[k] = v
        return await self._call(sess, step=step.id, answers=clean)

    def _live(self, session_id: str, phase: Phase) -> SetupSession:
        sess = self.session(session_id)
        if sess is None:
            raise SetupUnavailable("this setup page expired; start again")
        if sess.phase != phase:
            raise SetupRefused(f"setup is not waiting for {phase}")
        return sess

    async def _call(self, sess: SetupSession, *, step: str | None,
                    answers: Mapping[str, Any], allow_restart: bool = True) -> SetupSession:
        iid = sess.instance_id
        if self.caller is None:
            raise SetupUnavailable("connector runner is not available")
        try:
            raw = await self.caller.call_reserved(iid, "__setup", {
                "session": sess.id, "step": step, "answers": dict(answers)})
        except Exception as exc:
            return await self._fail(sess, f"the connector did not answer "
                                          f"({type(exc).__name__}: {exc})")
        try:
            res = parse_setup_result(raw)
        except ValueError as exc:
            return await self._fail(sess, f"invalid setup result: {exc}")
        try:
            return await self._apply(sess, res, allow_restart=allow_restart)
        except policy.SetupTextRejected as exc:
            return await self._fail(sess, f"refused: {exc}", refused=True)
        except SetupRefused as exc:
            return await self._fail(sess, f"refused: {exc}", refused=True)
        except UpdatePending:
            return await self._fail(sess, HELD_TEXT)

    async def _apply(self, sess: SetupSession, res: SetupResult, *,
                     allow_restart: bool = True) -> SetupSession:
        iid = sess.instance_id
        mj = await self.registry.manifest_json(iid)
        inst = await self.registry.instance(iid)
        assert inst is not None
        if res.status == "need_input":
            assert res.step is not None
            st = res.step
            for text in (st.title, st.message, *policy.schema_texts(st.schema)):
                policy.check_setup_text(text, server_hosts=self.server_hosts)
            hosts: dict[str, str] = {}
            for url in policy.help_urls(st.schema):
                hosts[url] = policy.check_help_url(url, mj.get("help_hosts") or ())
            if st.is_sensitive and \
                    select_auth(mj, effective_config(mj, inst.config)) != "interactive":
                raise SetupRefused("sensitive steps are allowed only for interactive auth")
            sess.step, sess.retry_after_s, sess.help_hosts = st, res.retry_after_s, hosts
            sess.phase, sess.message = "step", None
            return sess
        if res.status == "error":
            msg = self.scrubber.scrub(iid, res.message or "setup failed")
            try:
                policy.check_setup_text(msg, server_hosts=self.server_hosts)
            except policy.SetupTextRejected:
                msg = "The connector reported a setup error."
            if res.restart:
                if not allow_restart:  # at most one restart per owner action
                    return await self._fail(sess, "the connector kept restarting setup")
                return await self._restart(sess, msg)
            return await self._fail(sess, msg)
        # done: validate every output key before writing any of them
        outs = dict(res.secret_outputs)
        allowed = {str(s.get("name")) for s in mj.get("secrets") or []
                   if isinstance(s, Mapping) and s.get("output")}
        bad = sorted(k for k in outs if k not in allowed or is_reserved_tool(k)
                     or len(outs[k]) > MAX_OUTPUT_CHARS)
        for v in outs.values():
            self.scrubber.add_permanent(iid, v)
        if bad:
            raise SetupRefused(f"undeclared secret outputs {bad}")
        if outs and self.sink is None:
            raise SetupRefused("no secret store for outputs")
        for slot, value in outs.items():
            assert self.sink is not None
            await self.sink.write_output(iid, slot, value)
        label = res.account_label
        if label is not None:
            try:  # drawn on the setup page and in lists: same block list as step text
                policy.check_setup_text(label, server_hosts=self.server_hosts)
            except policy.SetupTextRejected:
                label = None
        await self.registry.set_account_label(iid, self.scrubber.scrub(iid, label)
                                              if label else None)
        await self.registry.store.audit(actor="owner", action="setup.done",
                                        connector_id=inst.connector_id, upstream_id=iid,
                                        detail={"outputs": sorted(outs),
                                                "started_by": sess.started_by})
        await self.registry.activate(iid)
        sess.phase, sess.step, sess.message = "done", None, None
        return sess

    async def _restart(self, sess: SetupSession, msg: str) -> SetupSession:
        sess.step = None
        out = await self._call(sess, step=None, answers={}, allow_restart=False)
        if out.phase == "step":
            out.message = msg
        return out

    async def _fail(self, sess: SetupSession, reason: str, *,
                    refused: bool = False) -> SetupSession:
        iid = sess.instance_id
        msg = self.scrubber.scrub(iid, reason)[:500]
        inst = await self.registry.instance(iid)
        if inst is not None and inst.state != "error":
            await self.registry.set_state(iid, "error", reason=msg)
        sess.phase, sess.step = "error", None
        sess.message = GENERIC_REFUSAL if refused else msg
        log.warning("connector setup stopped", extra={"fields": {
            "upstream": iid, "error_code": "setup_refused" if refused else "setup_error"}})
        return sess

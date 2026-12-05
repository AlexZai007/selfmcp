"""What can be approved on ``/i/<id>`` and what happens after the human factor verified.

A ``Subject`` turns an id into a ``Pending`` (core-written title, display-only summary,
the exact ``(action, target)`` the challenge is bound to) and, given the verified token,
consumes it and acts through the owning module's public API. Other modules add their own
with ``SubjectRegistry.add`` (vault reveals, panel actions).

Built in: outbox drafts, connector installs (review drafts), update proposals (an update
that changes egress is ``egress.widen``), and owner-initiated requests (``a_...``) for
notify-sink enabling and device registration.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import secrets
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import (
    VAULT_VERIFIED_ACTIONS,
    ApprovalAction,
    ApprovalError,
    ApprovalService,
    ApprovalTarget,
    ApprovalToken,
)
from selfmcp_core.contracts.outbox import Approval
from selfmcp_core.scrub import scrub

MAX_VALUE = 600
MAX_LINES = 24
REQUEST_TTL = timedelta(minutes=15)
REQUEST_PREFIX = "a_"
UPDATE_PREFIX = "u_"
TAINTED_WARNING = ("This was held for approval because the assistant had just read content "
                   "from outside. Check that it does what you asked.")


class SubjectError(Exception):
    """Shown to the owner as is: must never carry a secret or model-written text."""


@dataclass(frozen=True)
class Pending:
    id: str
    action: ApprovalAction
    target: ApprovalTarget
    title: str  # core-written
    summary: tuple[tuple[str, str], ...] = ()  # (label, value): escaped plain text
    warning: str | None = None
    expires_at: datetime | None = None
    approve_label: str = "Approve"
    can_reject: bool = True
    data: Any = field(default=None, repr=False, compare=False)  # subject's own record
    # Model-written arguments of a draft: drawn under their own heading with a fixed
    # prefix, never as ``summary`` rows, so a name cannot pass for a core label.
    args: tuple[ArgRow, ...] = ()
    args_note: str | None = None  # core-written, e.g. how many arguments are not shown


@dataclass(frozen=True)
class ArgRow:
    """One argument as the approve page shows it: ``name`` and ``shown`` (the clipped
    preview) are escaped plain text; ``full`` is the whole value behind an expander when
    ``shown`` had to be clipped (``None`` when nothing more exists)."""

    name: str
    shown: str
    full: str | None = None
    size: int = 0  # characters in ``full``


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str  # core-written
    status: str = "approved"
    next_path: str | None = None  # own-origin path offered as a link


class Subject(Protocol):
    name: str

    async def load(self, item_id: str) -> Pending | None: ...
    async def decide(self, pending: Pending, token: ApprovalToken, *, approve: bool,
                     approvals: ApprovalService) -> Outcome: ...


def clip(value: Any, limit: int = MAX_VALUE, *, count: bool = False) -> str:
    """Scrubbed, printable, at most about ``limit`` chars. ``count=True`` says how much
    was cut, so a clipped value never looks complete."""
    text = scrub(value if isinstance(value, str) else _flat(value))
    text = "".join(ch if ch.isprintable() or ch == "\n" else " " for ch in text)
    if len(text) <= limit:
        return text
    if count:
        return f"{text[:limit]}… ({len(text) - limit} more characters not shown)"
    return text[:limit - 1] + "…"


def _flat(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, Mapping):
        return ", ".join(f"{k}: {_flat(v)}" for k, v in value.items()) or "none"
    if isinstance(value, list | tuple | set | frozenset):
        return ", ".join(_flat(v) for v in value) or "none"
    return str(value)


def lines(pairs: Sequence[tuple[str, Any]]) -> tuple[tuple[str, str], ...]:
    return tuple((label, clip(v)) for label, v in pairs if v not in (None, "", [], {}))[
        :MAX_LINES]


class SubjectRegistry:
    def __init__(self) -> None:
        self.subjects: list[Subject] = []

    def add(self, subject: Subject, *, first: bool = False) -> None:
        self.subjects.insert(0, subject) if first else self.subjects.append(subject)

    async def find(self, item_id: str) -> tuple[Subject, Pending] | None:
        if not item_id or len(item_id) > 80:
            return None
        for subject in self.subjects:
            pending = await subject.load(item_id)
            if pending is not None:
                return subject, pending
        return None


# ------------------------------------------------------------------ outbox drafts

MAX_ARG = 400
MAX_ARGS = 18
CUT_WARNING = ("This preview is incomplete: the server stored only the beginning of the "
               "arguments. If you cannot see who it goes to, reject it.")
# The outbox flags a preview in which the scrubber hid a secret-shaped value (ADR 0041).
REDACTED_WARNING = ("Part of this was hidden because it looks like a secret; the hidden "
                    "value would be sent as written. Reject it if you did not expect one.")
# Where a send goes is shown before what it says: a long body must never push the
# recipient off the page. Unknown names follow, shortest value first.
_WHO = ("to", "cc", "bcc", "recipient", "recipients", "chat", "chat_id", "channel", "peer",
        "phone", "number", "email", "address", "user", "username", "url", "host", "from",
        "reply_to", "subject", "title", "name", "path", "file", "attachments")


class _Tail(str):
    """The value the stored preview ends in: only its beginning exists."""


TAIL_MARK = " … (cut here by the server)"


def _parse_args(raw: Any) -> tuple[list[tuple[str, Any]], bool]:
    """``(top-level arguments, cut)`` from a mapping, a list of pairs, a JSON object, or
    the beginning of one (the outbox may store canonical JSON cut at a length: every
    complete ``key: value`` is recovered and the last one is kept as far as it goes)."""
    if isinstance(raw, Mapping):
        return [(str(k), v) for k, v in raw.items()], False
    if isinstance(raw, list | tuple):
        ok = all(isinstance(p, list | tuple) and len(p) == 2 for p in raw)
        return ([(str(k), v) for k, v in raw], False) if ok else ([("Arguments", raw)], False)
    if not isinstance(raw, str):
        return ([] if raw is None else [("Arguments", raw)]), False
    try:
        whole = json.loads(raw)
    except ValueError:
        whole = None
    else:
        if isinstance(whole, dict):
            return [(str(k), v) for k, v in whole.items()], False
        return [("Arguments", whole)], False
    dec, n = json.JSONDecoder(), len(raw)
    i = len(raw) - len(raw.lstrip())
    if i >= n or raw[i] != "{":
        return [("Arguments", raw)], True
    i += 1
    out: list[tuple[str, Any]] = []
    while True:
        while i < n and raw[i] in " \t\r\n,":
            i += 1
        if i >= n or raw[i] == "}":
            break
        try:
            key, i = dec.raw_decode(raw, i)
        except ValueError:
            break  # cut inside a name: nothing of this argument survived
        while i < n and raw[i] in " \t\r\n":
            i += 1
        if i >= n or raw[i] != ":" or not isinstance(key, str):
            break
        i += 1
        while i < n and raw[i] in " \t\r\n":
            i += 1
        try:
            value, i = dec.raw_decode(raw, i)
        except ValueError:
            out.append((key, _Tail(raw[i:].lstrip('"'))))
            break
        out.append((key, value))
    return out, True


def _who_rank(name: str) -> int:
    low = name.lower()
    return _WHO.index(low) if low in _WHO else len(_WHO)


# Labels the page draws itself for a draft. An argument name never becomes one of these:
# arguments are drawn apart, each with ``ARG_PREFIX``, and a name equal to a core label is
# also marked, so "Tool: mail_send" written by a model cannot pass for the server's row.
CORE_LABELS = frozenset({"tool", "effect", "preview", "not shown", "connector", "source",
                         "network access", "requested by", "expires", "warning"})
ARG_PREFIX = "arg: "
RESERVED_MARK = " (written by the assistant)"
MAX_ARG_FULL = 20_000  # behind the expander; the outbox stores no more than this anyway
MAX_ARGS_FULL_TOTAL = 40_000  # all expanders of one page together


def arg_label(name: str) -> str:
    one = " ".join(clip(name, 40).split()) or "(no name)"
    if one.lower().strip(" :") in CORE_LABELS:
        one += RESERVED_MARK
    return ARG_PREFIX + one


def _arg_row(name: str, value: Any) -> ArgRow:
    if isinstance(value, _Tail):
        return ArgRow(arg_label(name), clip(str(value), MAX_ARG) + TAIL_MARK)
    whole = clip(value, MAX_ARG_FULL, count=True)
    if len(whole) <= MAX_ARG:
        return ArgRow(arg_label(name), whole or "(empty)")
    return ArgRow(arg_label(name), whole[:MAX_ARG - 1] + "…", full=whole, size=len(whole))


def draft_rows(tool: str, preview: Any
               ) -> tuple[tuple[tuple[str, str], ...], tuple[ArgRow, ...], str | None, bool]:
    """``(core rows, argument rows, note, cut)`` of a draft. Core rows are server-written
    labels only; each argument is clipped on its own, with the whole value behind an
    expander; ``cut`` is True when the stored preview itself was incomplete."""
    head: list[tuple[str, Any]] = [("Tool", tool)]
    if not isinstance(preview, Mapping):
        if preview is not None:
            head.append(("Preview", preview))
        return lines(head), (), None, False
    if preview.get("effect"):
        head.append(("Effect", preview["effect"]))
    raw = preview["fields"] if preview.get("fields") is not None else preview.get("args")
    args, cut = _parse_args(raw)
    if preview.get("truncated") or preview.get("cut"):
        cut = True
    shown = [_arg_row(k, v) for k, v in args]
    order = sorted(range(len(shown)), key=lambda j: (
        _who_rank(str(args[j][0])), len(shown[j].shown), j))
    rows = tuple((label, clip(v)) for label, v in head if v not in (None, "", [], {}))
    note = None
    if len(order) > MAX_ARGS:
        rest = ", ".join(clip(str(args[j][0]), 40) for j in order[MAX_ARGS:])
        note = clip(f"{len(order) - MAX_ARGS} more arguments not shown: {rest}", MAX_ARG,
                    count=True)
    picked: list[ArgRow] = []
    budget = MAX_ARGS_FULL_TOTAL
    for j in order[:MAX_ARGS]:
        row = shown[j]
        if row.full is not None:
            if row.size > budget:
                # Over the page's total: the clipped preview stays, the rest is not
                # embedded and the page says the preview is incomplete.
                row = ArgRow(row.name, row.shown)
                cut = True
            else:
                budget -= row.size
        picked.append(row)
    return rows, tuple(picked), note, cut

class DraftSubject:
    """``/i/d_...``: a send draft. The outbox gets the token unconsumed and consumes it
    itself right before sending (``OutboxService._authorize``)."""

    name = "draft"

    def __init__(self, outbox: Callable[[], Any], clock: Clock = system_clock) -> None:
        self._outbox, self.clock = outbox, clock

    async def load(self, item_id: str) -> Pending | None:
        ob = self._outbox()
        if ob is None or not item_id.startswith("d_") or not hasattr(ob, "get"):
            return None
        d = await ob.get(item_id)
        if d is None or d.status != "pending" or self.clock.now() >= d.expires_at:
            return None
        preview = await ob.preview(item_id) if hasattr(ob, "preview") else None
        rows, args, note, cut = draft_rows(d.exposed_name, preview)
        redacted = isinstance(preview, Mapping) and preview.get("redacted") is True
        warning = " ".join(w for w in (TAINTED_WARNING if d.tainted else None,
                                       CUT_WARNING if cut else None,
                                       REDACTED_WARNING if redacted else None) if w) or None
        return Pending(id=d.id, action="draft.approve", target=ApprovalTarget(d.id),
                       title=d.title or "Send this draft", summary=rows, args=args,
                       args_note=note, warning=warning, expires_at=d.expires_at,
                       approve_label="Send", data=d)

    async def decide(self, pending: Pending, token: ApprovalToken, *, approve: bool,
                     approvals: ApprovalService) -> Outcome:
        ob = self._outbox()
        try:
            await ob.approve(pending.id, Approval.from_token(token, approve=approve))
        finally:
            # The outbox consumes the token right before it acts. Whatever it did, the
            # token is dead after this line: an outbox that forgot cannot leave one live.
            with contextlib.suppress(ApprovalError):
                await approvals.consume(token, "draft.approve", pending.target)
        d = await ob.get(pending.id)
        status = d.status if d is not None else "unknown"
        if not approve:
            return Outcome(True, "Rejected. Nothing was sent.", "rejected")
        text = {"sent": "Sent.", "sending": "Approved. Sending now.",
                "approved": "Approved. Sending now."}.get(status)
        return Outcome(text is not None, text or "Approved, but sending failed. "
                       "Nothing more will be sent for this draft.", status)


# ------------------------------------------------------------------ connectors

class InstallSubject:
    """``/i/d_...`` of a connector review draft: first install (``connector.install``)."""

    name = "connector_install"

    def __init__(self, review: Callable[[], Any]) -> None:
        self._review = review

    async def load(self, item_id: str) -> Pending | None:
        rv = self._review()
        if rv is None or not item_id.startswith("d_"):
            return None
        d = await rv.drafts.get(item_id)
        if d is None or d.status != "pending" or d.outcome != "draft" or d.manifest is None:
            return None
        s = rv.summary(d)
        rows = [("Connector", s.get("id")), ("Name it reports", s.get("title")),
                ("Source", s.get("source")), ("Publisher", s.get("publisher")),
                ("Network access", describe_network(d.manifest)),
                ("Effects", s.get("effects")),
                ("Runs", s.get("run")),
                ("Secrets it asks for", [x.get("slot") for x in s.get("secret_slots") or []]),
                ("Requested by", "you" if d.channel == "owner" else "an AI client")]
        return Pending(id=d.id, action="connector.install", target=ApprovalTarget(d.id),
                       title="Install this connector", summary=lines(rows),
                       warning="Install only what you asked for. A connector runs code and "
                               "may reach the network listed above.",
                       approve_label="Install", data=d)

    async def decide(self, pending: Pending, token: ApprovalToken, *, approve: bool,
                     approvals: ApprovalService) -> Outcome:
        rv = self._review()
        await approvals.consume(token, "connector.install", pending.target)
        if not approve:
            await rv.reject(pending.id)
            return Outcome(True, "Rejected. Nothing was installed.", "rejected")
        inst = await rv.approve(pending.id)
        setup = inst.state in ("needs_config", "auth_required")
        return Outcome(True, "Installed." + (" It needs setup before it can be used."
                                             if setup else ""), "approved",
                       next_path=f"/c/{inst.id}/setup" if setup else None)


_EGRESS_RANK = {"none": 0, "allow": 1, "public": 2}


def network_of_manifest(manifest: Any) -> tuple[str, tuple[str, ...]]:
    """``(mode, sorted hosts)`` of a manifest's ``network`` block
    (``selfmcp_core.connectors.manifest.Network``: ``egress`` is the mode, ``hosts`` the
    CIDRs, names and ``{config.x}`` templates)."""
    net = manifest.get("network") if isinstance(manifest, Mapping) else None
    if not isinstance(net, Mapping):
        return "none", ()
    mode, hosts = net.get("egress") or "none", net.get("hosts") or ()
    if isinstance(mode, list | tuple):  # hosts given where the mode belongs: still hosts
        mode, hosts = "allow", (*mode, *hosts)
    if isinstance(hosts, str):
        hosts = (hosts,)
    return str(mode), tuple(sorted({str(h) for h in hosts}))


def describe_network(manifest: Any) -> str:
    mode, hosts = network_of_manifest(manifest)
    if mode == "none":
        return "none"
    if mode == "public":
        return "the whole internet: it can send anything anywhere"
    if mode == "allow":
        return "only these hosts: " + (", ".join(hosts) or "none")
    return f"{mode}: " + (", ".join(hosts) or "no host list")


def egress_widened(current: Any, new: Any) -> tuple[bool, tuple[str, ...]]:
    """``(widened, hosts that are new)``. Anything that is not provably the same or
    narrower is a widening: a higher or unknown mode, or a host the owner has not approved
    (a ``{config.x}`` template counts as a host by its text)."""
    old_mode, old_hosts = network_of_manifest(current)
    new_mode, new_hosts = network_of_manifest(new)
    added = tuple(h for h in new_hosts if h not in old_hosts)
    old_rank, new_rank = _EGRESS_RANK.get(old_mode), _EGRESS_RANK.get(new_mode)
    if old_rank is None or new_rank is None:
        return (old_mode, old_hosts) != (new_mode, new_hosts), added
    if new_rank != old_rank:
        return new_rank > old_rank, added if new_mode == "allow" else ()
    return (new_mode == "allow" and bool(added)), added if new_mode == "allow" else ()


class UpdateSubject:
    """``/i/u_<uuid>``: an update proposal. A proposal whose manifest changes egress is
    approved as ``egress.widen`` and shows both host lists."""

    name = "connector_update"

    def __init__(self, registry: Callable[[], Any]) -> None:
        self._registry = registry

    async def load(self, item_id: str) -> Pending | None:
        reg = self._registry()
        if reg is None or not item_id.startswith(UPDATE_PREFIX):
            return None
        try:
            uid = uuid.UUID(item_id[len(UPDATE_PREFIX):])
        except ValueError:
            return None
        prop = await reg.store.get_update(uid)
        if prop is None or prop.status != "pending":
            return None
        conn = await reg.connector(prop.connector_id)
        current: Mapping[str, Any] = conn.manifest_json if conn is not None else {}
        man = prop.diff.get("manifest") if isinstance(prop.diff, Mapping) else None
        new = man.get("new") if isinstance(man, Mapping) else None
        changed = list(man.get("changed_keys") or []) if isinstance(man, Mapping) else []
        rows: list[tuple[str, Any]] = [
            ("Connector", prop.connector_id),
            ("Code", "changes" if prop.from_digest != prop.to_digest else "unchanged"),
            ("Settings that change", [k for k in changed if not k.startswith("_")])]
        widen, added = egress_widened(current, new) if isinstance(new, Mapping) else (False, ())
        if isinstance(new, Mapping):
            if network_of_manifest(current) != network_of_manifest(new):
                rows += [("New hosts it could reach", list(added)),
                         ("Network access now", describe_network(current)),
                         ("Network access after", describe_network(new))]
            for key in ("effects", "secrets", "run"):
                if key in changed:
                    rows.append((f"New {key}", new.get(key)))
        return Pending(
            id=item_id, action="egress.widen" if widen else "connector.update",
            target=ApprovalTarget(str(uid)),
            title="Change this connector's network access" if widen
            else "Update this connector", summary=lines(rows),
            warning="After this the connector can reach everything listed under "
                    "\"Network access after\"." if widen else None,
            approve_label="Allow" if widen else "Update", data=uid)

    async def decide(self, pending: Pending, token: ApprovalToken, *, approve: bool,
                     approvals: ApprovalService) -> Outcome:
        reg = self._registry()
        await approvals.consume(token, pending.action, pending.target)
        await reg.decide_update(pending.data, approve=approve, actor=f"owner:{token.method}")
        return Outcome(True, "Updated." if approve else "Rejected. Nothing changed.",
                       "approved" if approve else "rejected")


# ------------------------------------------------------------------ owner requests

@dataclass(frozen=True)
class Request:
    """Something the owner started in the panel that needs the human factor."""

    id: str
    action: ApprovalAction
    params: Mapping[str, Any]
    created_at: datetime
    expires_at: datetime
    status: str = "pending"  # pending | deciding | approved | rejected


class RequestHandler(Protocol):
    """One request kind. ``describe`` validates ``params`` (raise ``SubjectError``) and
    returns title, summary rows, warning; ``run`` acts after the token was consumed."""

    def describe(self, params: Mapping[str, Any]) -> tuple[
        str, Sequence[tuple[str, Any]], str | None]: ...
    async def run(self, params: Mapping[str, Any], token: ApprovalToken) -> Outcome: ...


class RequestSubject:
    """``/i/a_...``. Requests live in this process (one app worker in alpha, ARCH §5.7)
    for 15 minutes; a restart drops them and the owner starts the action again. Panel
    handlers create them, and since ADR 0096 owner tools whose action the owner set to
    "ask" (MCP remove, vault changes): their handlers check every id against core data
    and show model-chosen text only as marked values, never as the title."""

    name = "request"

    def __init__(self, clock: Clock = system_clock, *, max_pending: int = 200) -> None:
        self.clock, self.max_pending = clock, max_pending
        self.handlers: dict[str, RequestHandler] = {}
        self.rows: dict[str, Request] = {}

    def handle(self, action: ApprovalAction, handler: RequestHandler) -> None:
        if action in VAULT_VERIFIED_ACTIONS:
            raise ValueError("vault approvals are verified and consumed by vaultd")
        self.handlers[action] = handler

    def create(self, action: ApprovalAction, params: Mapping[str, Any]) -> Request:
        handler = self.handlers.get(action)
        if handler is None:
            raise SubjectError("this action cannot be requested here")
        handler.describe(params)
        now = self.clock.now()
        for key in [k for k, r in self.rows.items() if r.expires_at <= now]:
            del self.rows[key]
        if len(self.rows) >= self.max_pending:
            raise SubjectError("too many requests are waiting; try again later")
        req = Request(id=REQUEST_PREFIX + secrets.token_urlsafe(12), action=action,
                      params=dict(params), created_at=now, expires_at=now + REQUEST_TTL)
        self.rows[req.id] = req
        return req

    async def load(self, item_id: str) -> Pending | None:
        req = self.rows.get(item_id)
        if req is None or req.status != "pending" or self.clock.now() >= req.expires_at:
            return None
        title, rows, warning = self.handlers[req.action].describe(req.params)
        return Pending(id=req.id, action=req.action, target=ApprovalTarget(req.id),
                       title=title, summary=lines(rows), warning=warning,
                       expires_at=req.expires_at, data=req)

    async def decide(self, pending: Pending, token: ApprovalToken, *, approve: bool,
                     approvals: ApprovalService) -> Outcome:
        req = self.rows.get(pending.id)
        if req is None or req.status != "pending":
            raise SubjectError("this request is no longer waiting")
        # Claimed before the first await: two tabs with two verified challenges for one
        # request cannot both get past this line, so the handler runs once.
        self.rows[req.id] = dataclasses.replace(req, status="deciding")
        try:
            await approvals.consume(token, req.action, pending.target)
        except BaseException:
            self.rows[req.id] = req
            raise
        self.rows[req.id] = dataclasses.replace(
            req, status="approved" if approve else "rejected")
        if not approve:
            return Outcome(True, "Rejected. Nothing changed.", "rejected")
        return await self.handlers[req.action].run(req.params, token)


class NotifyEnable:
    """``notify.enable``: params ``{"instance": id, "previews": bool | None}``."""

    def __init__(self, notify: Callable[[], Any]) -> None:
        self._notify = notify

    def describe(self, params: Mapping[str, Any]) -> tuple[
            str, Sequence[tuple[str, Any]], str | None]:
        inst = params.get("instance")
        previews = params.get("previews")
        if not isinstance(inst, str) or not inst or previews not in (None, True, False):
            raise SubjectError("a notification sink request needs an instance")
        rows = [("Service", params.get("title") or inst),
                ("Message previews", {True: "on: it will receive the text of your drafts",
                                      False: "off", None: "default for this service"}[previews])]
        return ("Send notifications through this service", rows,
                "This service will learn when you have drafts to approve.")

    async def run(self, params: Mapping[str, Any], token: ApprovalToken) -> Outcome:
        svc = self._notify()
        if svc is None:
            raise SubjectError("notifications are not available on this server")
        await svc.enable(str(params["instance"]), accept_warning=True,
                         previews=params.get("previews"), actor=f"owner:{token.method}")
        return Outcome(True, "Enabled. It can open the approve page; it cannot approve.")


class DeviceRegister:
    """``device.register``: params ``{"name", "kind", "os"?}`` (IMP-4: a device record
    needs an owner authentication event)."""

    def __init__(self, devices: Callable[[], Any]) -> None:
        self._devices = devices

    def describe(self, params: Mapping[str, Any]) -> tuple[
            str, Sequence[tuple[str, Any]], str | None]:
        name, kind = params.get("name"), params.get("kind")
        if not isinstance(name, str) or not name.strip() or not isinstance(kind, str):
            raise SubjectError("a device request needs a name and a kind")
        return ("Register a new device",
                [("Name", name), ("Kind", kind), ("System", params.get("os"))],
                "Devices only decide which instructions apply where. They never grant access.")

    async def run(self, params: Mapping[str, Any], token: ApprovalToken) -> Outcome:
        reg = self._devices()
        if reg is None:
            raise SubjectError("devices are not available on this server")
        try:
            dev = await reg.add(principal_id="owner", name=str(params["name"]),
                                kind=params["kind"], os=params.get("os"),
                                approved_by=token.method)
        except ValueError as exc:  # DeviceError: bad kind, name taken
            raise SubjectError(str(exc)) from exc
        return Outcome(True, f"Registered {clip(dev.name, 60)}.")



class NotesDelete:
    """``notes.delete`` (ADR 0096): params ``{"path", "ctx": CallContext, "client"?}``;
    one git commit, restored with ``notes_revert`` or the viewer's Revert."""

    def __init__(self, service: Any) -> None:
        self._service = service

    def describe(self, params: Mapping[str, Any]) -> tuple[
            str, Sequence[tuple[str, Any]], str | None]:
        if not isinstance(params.get("path"), str) or params.get("ctx") is None:
            raise SubjectError("a delete request needs a note")
        return ("Delete a note", [("Note", params["path"]), ("Asked by", params.get("client"))],
                "It can be brought back from the note history (Revert).")

    async def run(self, params: Mapping[str, Any], token: ApprovalToken) -> Outcome:
        try:
            await self._service.delete(params["ctx"], str(params["path"]),
                                       recursive=params.get("recursive") is True)
        except Exception as exc:
            raise SubjectError("the note could not be deleted") from exc
        return Outcome(True, "Deleted. It can be brought back from its history.")


class ConnectorRemove:
    """``connector.remove`` (ADR 0096): params ``{"instance": id, "client"?}``. Stops the
    runner, unbinds its vault slots (the secrets stay in the vault) and logs who did it."""

    def __init__(self, registry: Callable[[], Any]) -> None:
        self._registry = registry

    def describe(self, params: Mapping[str, Any]) -> tuple[
            str, Sequence[tuple[str, Any]], str | None]:
        if not isinstance(params.get("instance"), str):
            raise SubjectError("a remove request needs a service")
        return ("Remove a connected service",
                [("Service", params.get("title") or params["instance"]),
                 ("Asked by", params.get("client"))],
                "Its tools disappear. Its secrets stay in your vault.")

    async def run(self, params: Mapping[str, Any], token: ApprovalToken) -> Outcome:
        reg = self._registry()
        if reg is None:
            raise SubjectError("connectors are not available on this server")
        try:
            await reg.remove(str(params["instance"]), actor=f"owner:{token.method}")
        except Exception as exc:
            raise SubjectError("the service could not be removed; see panel -> MCP") from exc
        return Outcome(True, "Removed. Its secrets are still in your vault.",
                       next_path="/panel/mcp")

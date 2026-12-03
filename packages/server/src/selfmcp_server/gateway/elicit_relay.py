"""Upstream-initiated elicitation: Inbox only (ARCH §4.6, ADR 0020 #20, ADR 0036).

A connector that asks *us* a question (``elicitation/create`` mid-call, or an
``InputRequiredResult`` on 2026-07-28 connections) never reaches the AI client by default:

* the question is checked (setup-page block list, form subset, no secrets in form mode,
  plain https link in URL mode), stored as an Inbox item and the upstream is told ``cancel``;
* the calling tool gets an ``isError: false`` notice written by core; the upstream's text
  never enters the model channel;
* the owner answers in the Inbox (CLI now, panel in M3). The answer is bound to the call
  that triggered it (instance + tool + arguments + principal + connection + the question)
  and is handed to the upstream when that same call is made again. It is used up
  (``delivered``, wiped) only when that call ends without a new question, so a call that
  asks several questions in a row never makes the owner answer one twice;
* only the owner's own calls file questions: a guest call is told ``decline`` and the
  owner sees a closed "asked during a guest call" entry (guest elicitation: M7);
* relay to the AI client as form elicitation exists only for ``first_party``/``curated``
  instances whose owner turned it on, is labelled with the instance title and bound to
  principal + connection by a signed ``requestState`` (IMP-7). ``finish`` then returns the
  Inbox notice *and* ``ToolResult.input_required``; the front asks the client and retries
  the call with ``CallContext.input_response`` (ADR 0044). The question stays in the
  Inbox either way, so a client that drops the request loses nothing.

Transport wiring: build one ``ElicitSession`` per upstream call, pass ``session.callback``
as the SDK client's ``elicitation_callback`` (or feed raw params to ``session.on_elicit``)
and return ``await session.finish(result)`` (always: it commits or returns the answers).
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import secrets as _secrets
import weakref
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, TypeVar
from urllib.parse import parse_qsl, urlsplit

import mcp_types as types
import typer
from sqlalchemy import cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.dispatch import CallContext
from selfmcp_core.contracts.tools import InputRequest, InputResponse, ToolResult
from selfmcp_core.db.models import SettingRow
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.connectors.policy import SetupTextRejected, check_setup_text

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

log = logging.getLogger(__name__)

ITEM_TTL = timedelta(hours=24)  # a question nobody answered expires
ANSWER_TTL = timedelta(hours=24)  # an answer waits this long (from the answer) for the retry
HANDED_LEASE = timedelta(minutes=10)  # a call that never finished gives its answers back
KEEP_CLOSED = timedelta(days=30)  # closed items stay listed this long
RELAY_STATE_TTL = timedelta(minutes=15)
RELAY_TRUST = frozenset({"first_party", "curated"})
MAX_PENDING_PER_INSTANCE = 20
MAX_MESSAGE = 2000
MAX_FIELDS = 20
MAX_SCHEMA_BYTES = 8192
MAX_URL = 2000
INPUT_KEY = "upstream_question"

Mode = Literal["form", "url"]
# pending -> answered|declined <-> handed -> delivered; open -> expired; refused is born
# closed. ``handed`` = given to a call that has not ended yet (ADR 0036 point 3).
Status = Literal["pending", "answered", "declined", "handed", "delivered", "expired",
                 "refused"]
OPEN: frozenset[str] = frozenset({"pending", "answered", "declined", "handed"})
T = TypeVar("T")

_ITEM = "elicit_relay/item/"
_TOGGLE = "elicit_relay/relay/"
_PRIMS = {"string", "number", "integer", "boolean"}
_SCHEMA_KEYS = {"type", "properties", "required", "title", "description", "$schema"}
# Everything a field may carry; any other key refuses the question, so no text can hide
# in a key the checks do not read.
_FIELD_KEYS = {"type", "title", "description", "default", "format", "enum", "enumNames",
               "oneOf", "anyOf", "minLength", "maxLength", "minimum", "maximum", "items",
               "minItems", "maxItems", "uniqueItems"}
_ITEMS_KEYS = {"type", "title", "enum", "enumNames", "oneOf", "anyOf"}
_OPTION_KEYS = {"const", "title"}
_FORMATS = {"email", "uri", "date", "date-time"}
_COUNTS = ("minLength", "maxLength", "minItems", "maxItems")
_SILENT = {"type", "format", "$schema"}  # schema keywords, never shown as text
# F18: credentials never travel in a URL-mode link (query or fragment keys).
_URL_SECRET_KEY = re.compile(
    r"(^|[^a-z])(pass(word|wd|phrase)?|pwd|secret|(access|id|auth|refresh|bearer)?[\W_]*"
    r"token|api[\W_]*key|key|credentials?|jwt|bearer|auth|sig(nature)?)$")
# F18: a server MUST NOT ask for these in form mode; such a question is refused.
_SENSITIVE = re.compile(
    r"pass[\W_]*(word|phrase|code)|\bsecret\b|api[\W_]*key|(access|auth|bearer|refresh)"
    r"[\W_]*token|private[\W_]*key|\bcvv\b|\bcvc\b|card[\W_]*number|seed[\W_]*phrase|"
    r"one[\W_]*time[\W_]*(code|password)|\botp\b|\b2fa\b|verification[\W_]*code|\bpin\b")


# ------------------------------------------------------------------ errors

DECIDED = ("answered", "declined")  # the owner chose; not yet handed to the upstream


class RelayError(Exception):
    code = "elicit_error"


class NotOwner(RelayError):
    code = "owner_only"


class ItemNotFound(RelayError):
    code = "not_found"


class ItemClosed(RelayError):
    code = "not_pending"


class AnswerInvalid(RelayError):
    code = "invalid_answer"


class RelayNotAllowed(RelayError):
    code = "relay_not_allowed"


class RelayStateRejected(RelayError):
    code = "request_state_rejected"


class QuestionRefused(ValueError):
    """The upstream's question may not be shown to anyone."""


# ------------------------------------------------------------------ records

class InstanceView(Protocol):
    """What the relay needs from an instance (``InstanceRecord`` and the connector
    provider both fit). ``trust`` is the derived one, never a manifest value."""

    @property
    def id(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def trust(self) -> str: ...


class Signer(Protocol):
    def sign(self, payload: dict[str, Any]) -> str: ...
    def unsign(self, blob: str) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class OwnerSession:
    """Proof that the caller is the owner in person. Built only by owner-auth flows (the
    CLI on the server host; the panel session from M3), never from an MCP credential."""

    channel: Literal["cli", "panel"]


@dataclass(frozen=True)
class ElicitItem:
    id: str  # "q_..."
    instance_id: str
    title: str  # instance title at the time of asking
    trust: str
    mode: Mode
    message: str  # scrubbed upstream text; shown only in the Inbox (or a permitted relay)
    tool: str
    call_id: str
    principal_id: str
    connection_id: str
    bind: str  # hash of the call + question the answer belongs to
    status: Status
    created_at: datetime
    expires_at: datetime
    schema: dict[str, Any] | None = None  # form mode
    url: str | None = None  # URL mode
    host: str | None = None
    action: str | None = None  # accept|decline once the owner decided
    answer: dict[str, Any] | None = None
    answered_via: str | None = None  # inbox:cli | inbox:panel | client
    answered_at: datetime | None = None
    reason: str | None = None  # why a question was refused
    asked_by: str | None = None  # owner | guest: whose call triggered the question
    client: str | None = None  # that connection's display label (cleaned, display only)
    handed_at: datetime | None = None  # set while status is ``handed``

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        for k in _DATES:
            d[k] = d[k].isoformat() if d[k] is not None else None
        return d

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> ElicitItem:
        kw: dict[str, Any] = {f: d.get(f) for f in cls.__dataclass_fields__}
        for k in _DATES:
            if kw[k] is not None:
                kw[k] = datetime.fromisoformat(kw[k])
        return cls(**kw)

    def view(self) -> dict[str, Any]:
        """Owner-facing view (CLI / panel): framed question, no binding hash."""
        d = {k: v for k, v in self.to_json().items() if k not in ("bind", "answer")}
        d["question"] = frame(self.title, self.message)
        d["asked_by"] = self.asked_by or "owner"
        return d


_DATES = ("created_at", "expires_at", "answered_at", "handed_at")


@dataclass(frozen=True)
class NewQuestion:
    """All an ``on_new`` hook (e.g. a notify sink) ever gets: ids, the instance title and
    the mode. Never the upstream's text, schema or link (ADR 0020 #24)."""

    item_id: str
    instance_id: str
    instance_title: str
    mode: Mode


def frame(title: str, message: str) -> str:
    """The one frame every upstream question is shown in: the instance asks, not core."""
    return f"{title} asks: {message}"


# ------------------------------------------------------------------ question checks

def _str(d: Mapping[str, Any], *keys: str) -> str | None:
    for k in keys:
        if isinstance(d.get(k), str):
            return str(d[k])
    return None


def _scalar(v: Any) -> bool:
    return isinstance(v, str | int | float | bool)


def _num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _check_choices(p: Mapping[str, Any]) -> None:
    """``enum`` / ``enumNames`` / ``oneOf`` / ``anyOf`` of a field or of array ``items``."""
    for key in ("enum", "enumNames"):
        if key in p and not (isinstance(p[key], list) and p[key] and all(
                isinstance(x, str) if key == "enumNames" else _scalar(x) for x in p[key])):
            raise QuestionRefused(f"form `{key}` must be a list of plain values")
    for key in ("oneOf", "anyOf"):
        if key not in p:
            continue
        opts = p[key]
        if not isinstance(opts, list) or not opts:
            raise QuestionRefused(f"form `{key}` must be a list of choices")
        for o in opts:
            if not isinstance(o, Mapping) or set(o) - _OPTION_KEYS or not _scalar(
                    o.get("const")) or not isinstance(o.get("title", ""), str):
                raise QuestionRefused(f"form `{key}` choices must be const + title")


def _check_field(p: Mapping[str, Any]) -> None:
    if set(p) - _FIELD_KEYS:
        raise QuestionRefused("form field uses unsupported keys")
    typ = p.get("type")
    if typ == "array":
        items = p.get("items")
        if not isinstance(items, Mapping) or items.get("type", "string") != "string" \
                or set(items) - _ITEMS_KEYS or not isinstance(items.get("title", ""), str):
            raise QuestionRefused("form arrays must be of strings")
        _check_choices(items)
    elif typ not in _PRIMS:
        raise QuestionRefused("form fields must be string/number/integer/boolean/array")
    if "items" in p and typ != "array":
        raise QuestionRefused("form field uses unsupported keys")
    if p.get("format") == "password":
        raise QuestionRefused("secrets are never asked in form mode")
    if "format" in p and p["format"] not in _FORMATS:
        raise QuestionRefused("form field uses an unsupported format")
    for key in ("title", "description"):
        if key in p and not isinstance(p[key], str):
            raise QuestionRefused(f"form `{key}` must be text")
    d = p.get("default")
    if d is not None and not _scalar(d) and not (
            isinstance(d, list) and all(isinstance(x, str) for x in d)):
        raise QuestionRefused("form `default` must be a plain value")
    for key in _COUNTS:  # the owner's answer is checked against these: numbers only
        if key in p and not (isinstance(p[key], int) and not isinstance(p[key], bool)
                             and p[key] >= 0):
            raise QuestionRefused(f"form `{key}` must be a whole number")
    for key in ("minimum", "maximum"):
        if key in p and not _num(p[key]):
            raise QuestionRefused(f"form `{key}` must be a number")
    if "uniqueItems" in p and not isinstance(p["uniqueItems"], bool):
        raise QuestionRefused("form `uniqueItems` must be true or false")
    _check_choices(p)


def check_form_schema(schema: Any) -> dict[str, Any]:
    """The elicitation form subset (F18): a flat object of primitives / string arrays.
    Keys are an allow-list at every level."""
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        raise QuestionRefused("form schema must be an object")
    if set(schema) - _SCHEMA_KEYS:
        raise QuestionRefused("form schema uses unsupported keys")
    for key in ("title", "description"):
        if key in schema and not isinstance(schema[key], str):
            raise QuestionRefused(f"form `{key}` must be text")
    props = schema.get("properties")
    if not isinstance(props, Mapping) or not props or len(props) > MAX_FIELDS:
        raise QuestionRefused(f"form must have 1..{MAX_FIELDS} fields")
    for name, p in props.items():
        if not isinstance(name, str) or not isinstance(p, Mapping):
            raise QuestionRefused("form field must be an object")
        _check_field(p)
    req = schema.get("required", [])
    if not isinstance(req, list) or any(r not in props for r in req):
        raise QuestionRefused("form `required` must list declared fields")
    try:
        out = json.loads(json.dumps(schema))
    except (TypeError, ValueError):
        raise QuestionRefused("form schema is not plain JSON") from None
    if len(json.dumps(out)) > MAX_SCHEMA_BYTES:
        raise QuestionRefused("form schema is too large")
    return dict(out)


def form_texts(schema: Mapping[str, Any]) -> list[str]:
    """Every string of a form schema a person (or a relayed client) can see: field names,
    titles, descriptions, defaults, choices and their labels, at any depth. A generic walk,
    so a key added to the allow-list later cannot be forgotten here."""
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, Mapping):
            for k, v in node.items():
                if k == "properties" and isinstance(v, Mapping):
                    for name, p in v.items():
                        out.append(str(name))
                        walk(p)
                elif k not in _SILENT:
                    walk(v)

    walk(schema)
    return out


def check_url(url: Any, server_hosts: Iterable[str]) -> tuple[str, str]:
    if not isinstance(url, str) or not url or len(url) > MAX_URL or not url.isascii() \
            or any(c.isspace() for c in url):
        raise QuestionRefused("link must be a plain https link")
    u = urlsplit(url)
    host = (u.hostname or "").casefold().strip(".")
    if u.scheme != "https" or not host or u.username or u.password:
        raise QuestionRefused("link must be a plain https link")
    if host in {h.casefold().strip(".") for h in server_hosts}:
        raise QuestionRefused("link points at this server")
    for part in (u.query, u.fragment):
        for key, _ in parse_qsl(part, keep_blank_values=True):
            if _URL_SECRET_KEY.search(key.casefold()):
                raise QuestionRefused("link carries a credential")
    return url, host


def _options(p: Mapping[str, Any]) -> list[Any] | None:
    if isinstance(p.get("enum"), list):
        return list(p["enum"])
    for key in ("oneOf", "anyOf"):
        if isinstance(p.get(key), list):
            return [o.get("const") for o in p[key] if isinstance(o, Mapping)]
    return None


def _check_value(name: str, p: Mapping[str, Any], v: Any) -> None:
    typ = p.get("type")
    bad = AnswerInvalid(f"{name}: expected {typ}")
    if typ == "array":
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise bad
        allowed = _options(p.get("items") or {})
        if allowed is not None and any(x not in allowed for x in v):
            raise AnswerInvalid(f"{name}: not one of the offered choices")
        if len(v) < int(p.get("minItems", 0)) or len(v) > int(p.get("maxItems", 100)):
            raise AnswerInvalid(f"{name}: wrong number of choices")
        return
    if typ == "boolean":
        if not isinstance(v, bool):
            raise bad
    elif typ == "string":
        if not isinstance(v, str):
            raise bad
        if len(v) < int(p.get("minLength", 0)) or len(v) > int(p.get("maxLength", 4000)):
            raise AnswerInvalid(f"{name}: wrong length")
    else:
        if isinstance(v, bool) or not isinstance(v, int | float) \
                or (typ == "integer" and not isinstance(v, int)):
            raise bad
        if ("minimum" in p and v < p["minimum"]) or ("maximum" in p and v > p["maximum"]):
            raise AnswerInvalid(f"{name}: out of range")
    allowed = _options(p)
    if allowed is not None and v not in allowed:
        raise AnswerInvalid(f"{name}: not one of the offered choices")


def validate_answer(schema: Mapping[str, Any], content: Any) -> dict[str, Any]:
    if not isinstance(content, Mapping):
        raise AnswerInvalid("answer must be an object")
    props: Mapping[str, Any] = schema.get("properties") or {}
    unknown = sorted(set(content) - set(props))
    if unknown:
        raise AnswerInvalid(f"unknown fields: {', '.join(map(str, unknown))}")
    missing = [r for r in schema.get("required", []) if content.get(r) is None]
    if missing:
        raise AnswerInvalid(f"missing fields: {', '.join(missing)}")
    out: dict[str, Any] = {}
    for name, v in content.items():
        if v is None:
            continue
        _check_value(name, props[name], v)
        out[name] = v
    return out


def coerce_field(schema: Mapping[str, Any], name: str, raw: str) -> Any:
    """``name=value`` from the command line into the field's declared type."""
    p = (schema.get("properties") or {}).get(name)
    if not isinstance(p, Mapping):
        raise AnswerInvalid(f"unknown fields: {name}")
    typ = p.get("type")
    try:
        if typ == "boolean":
            if raw.casefold() not in ("true", "false", "yes", "no", "1", "0"):
                raise ValueError(raw)
            return raw.casefold() in ("true", "yes", "1")
        if typ == "integer":
            return int(raw)
        if typ == "number":
            return float(raw)
    except ValueError:
        raise AnswerInvalid(f"{name}: expected {typ}") from None
    if typ == "array":
        return [x.strip() for x in raw.split(",") if x.strip()]
    return raw


def client_supports_form(capabilities: Mapping[str, Any] | None) -> bool:
    """F19: a bare ``elicitation{}`` means form only."""
    el = (capabilities or {}).get("elicitation")
    return isinstance(el, Mapping) and ("form" in el or not el)


# ------------------------------------------------------------------ stores

class ElicitStore(Protocol):
    async def put(self, item: ElicitItem) -> None: ...
    async def add_pending(self, item: ElicitItem, cap: int) -> Literal["ok", "exists", "full"]:
        """Insert a new pending item in one step: ``exists`` when its id is taken,
        ``full`` when the instance already has ``cap`` pending items."""
    async def get(self, item_id: str) -> ElicitItem | None: ...
    async def items(self, *, bind: str | None = None) -> list[ElicitItem]: ...
    async def move(self, item_id: str, frm: Sequence[str],
                   patch: Mapping[str, Any]) -> ElicitItem | None:
        """Atomically patch an item whose status is in ``frm``; None if it is not."""
    async def drop(self, item_id: str) -> None: ...
    async def relay_on(self, instance_id: str) -> bool: ...
    async def set_relay(self, instance_id: str, on: bool) -> None: ...


class MemoryElicitStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.toggles: set[str] = set()

    async def put(self, item: ElicitItem) -> None:
        self.rows[item.id] = item.to_json()

    async def add_pending(self, item: ElicitItem, cap: int) -> Literal["ok", "exists", "full"]:
        if item.id in self.rows:
            return "exists"
        if sum(1 for r in self.rows.values() if r["status"] == "pending"
               and r["instance_id"] == item.instance_id) >= cap:
            return "full"
        self.rows[item.id] = item.to_json()
        return "ok"

    async def get(self, item_id: str) -> ElicitItem | None:
        row = self.rows.get(item_id)
        return ElicitItem.from_json(row) if row else None

    async def items(self, *, bind: str | None = None) -> list[ElicitItem]:
        out = [ElicitItem.from_json(r) for r in self.rows.values()
               if bind is None or r["bind"] == bind]
        return sorted(out, key=lambda i: (i.created_at, i.id))

    async def move(self, item_id: str, frm: Sequence[str],
                   patch: Mapping[str, Any]) -> ElicitItem | None:
        row = self.rows.get(item_id)
        if row is None or row["status"] not in frm:
            return None
        row.update(json.loads(json.dumps(dict(patch))))
        return ElicitItem.from_json(row)

    async def drop(self, item_id: str) -> None:
        self.rows.pop(item_id, None)

    async def relay_on(self, instance_id: str) -> bool:
        return instance_id in self.toggles

    async def set_relay(self, instance_id: str, on: bool) -> None:
        (self.toggles.add if on else self.toggles.discard)(instance_id)


class PgElicitStore:
    """Rows of the ``settings`` key/value table under ``elicit_relay/`` (ADR 0036: no new
    table before the M3 Inbox)."""

    def __init__(self, engine: Callable[[], AsyncEngine]) -> None:
        self._engine = engine

    async def _upsert(self, key: str, value: Any) -> None:
        stmt = pg_insert(SettingRow).values(key=key, value_json=value)
        stmt = stmt.on_conflict_do_update(index_elements=[SettingRow.key], set_={
            "value_json": stmt.excluded.value_json, "updated_at": func.now()})
        async with self._engine().begin() as conn:
            await conn.execute(stmt)

    async def put(self, item: ElicitItem) -> None:
        await self._upsert(_ITEM + item.id, item.to_json())

    async def add_pending(self, item: ElicitItem, cap: int) -> Literal["ok", "exists", "full"]:
        """One transaction under a per-instance advisory lock, so two processes can neither
        file the same question twice nor pass the cap together."""
        js = SettingRow.value_json
        async with self._engine().begin() as conn:
            await conn.execute(select(func.pg_advisory_xact_lock(
                func.hashtext(_ITEM + item.instance_id))))
            if (await conn.execute(select(SettingRow.key).where(
                    SettingRow.key == _ITEM + item.id))).first():
                return "exists"
            n = (await conn.execute(select(func.count()).select_from(SettingRow).where(
                SettingRow.key.startswith(_ITEM, autoescape=True),
                js["status"].astext == "pending",
                js["instance_id"].astext == item.instance_id))).scalar_one()
            if n >= cap:
                return "full"
            await conn.execute(pg_insert(SettingRow).values(
                key=_ITEM + item.id, value_json=item.to_json()))
        return "ok"

    async def get(self, item_id: str) -> ElicitItem | None:
        async with self._engine().connect() as conn:
            row = (await conn.execute(select(SettingRow.value_json).where(
                SettingRow.key == _ITEM + item_id))).first()
        return ElicitItem.from_json(row[0]) if row else None

    async def items(self, *, bind: str | None = None) -> list[ElicitItem]:
        stmt = select(SettingRow.value_json).where(
            SettingRow.key.startswith(_ITEM, autoescape=True))
        if bind is not None:
            stmt = stmt.where(SettingRow.value_json["bind"].astext == bind)
        async with self._engine().connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return sorted((ElicitItem.from_json(r[0]) for r in rows),
                      key=lambda i: (i.created_at, i.id))

    async def move(self, item_id: str, frm: Sequence[str],
                   patch: Mapping[str, Any]) -> ElicitItem | None:
        stmt = update(SettingRow).where(
            SettingRow.key == _ITEM + item_id,
            SettingRow.value_json["status"].astext.in_(list(frm)),
        ).values(value_json=SettingRow.value_json.op("||")(cast(dict(patch), JSONB)),
                 updated_at=func.now()).returning(SettingRow.value_json)
        async with self._engine().begin() as conn:
            row = (await conn.execute(stmt)).first()
        return ElicitItem.from_json(row[0]) if row else None

    async def drop(self, item_id: str) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(delete(SettingRow).where(SettingRow.key == _ITEM + item_id))

    async def relay_on(self, instance_id: str) -> bool:
        async with self._engine().connect() as conn:
            row = (await conn.execute(select(SettingRow.value_json).where(
                SettingRow.key == _TOGGLE + instance_id))).first()
        return bool(row and row[0] is True)

    async def set_relay(self, instance_id: str, on: bool) -> None:
        await self._upsert(_TOGGLE + instance_id, bool(on))


# ------------------------------------------------------------------ the relay

def _unhand(item: ElicitItem) -> dict[str, Any]:
    return {"status": "answered" if item.action == "accept" else "declined",
            "handed_at": None}


def _clean_label(label: str) -> str:
    """A connection label for the owner's eyes: short, printable, not core-like."""
    text = re.sub(r"[^\w .()/@+-]", "?", label or "")[:60].strip()
    try:
        check_setup_text(text)
    except SetupTextRejected:
        return ""
    return text


def _bind(inst_id: str, tool: str, args: Mapping[str, Any], principal: Principal,
          question: Mapping[str, Any]) -> str:
    doc = [inst_id, tool, args, principal.principal_id, str(principal.connection_id), question]
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


class ElicitRelay:
    def __init__(self, store: ElicitStore, *, clock: Clock = system_clock,
                 signer: Signer | None = None, scrubber: Scrubber | None = None,
                 server_hosts: Iterable[str] = (),
                 on_new: Callable[[NewQuestion], Awaitable[None]] | None = None) -> None:
        self.store = store
        self.clock = clock
        self.signer = signer
        self.scrubber = scrubber or default_scrubber
        self.server_hosts = tuple(server_hosts)
        self.on_new = on_new  # e.g. a notify sink; gets ids + title only (NewQuestion)

    def session(self, inst: InstanceView, tool: str, args: Mapping[str, Any],
                ctx: CallContext) -> ElicitSession:
        return ElicitSession(self, inst, tool, dict(args), ctx)

    # ---- reading
    async def _sweep(self, item: ElicitItem) -> ElicitItem | None:
        now = self.clock.now()
        if item.status == "handed" and (item.handed_at or item.created_at) + HANDED_LEASE <= now:
            # the call it was given to never finished: the answer waits for a retry again
            item = await self.store.move(item.id, ["handed"], _unhand(item)) or item
        if item.status in OPEN and item.expires_at <= now:
            item = await self.store.move(item.id, sorted(OPEN), {"status": "expired",
                                                                 "answer": None}) or item
        if item.status not in OPEN and item.expires_at + KEEP_CLOSED <= now:
            await self.store.drop(item.id)
            return None
        return item

    async def items(self, *, pending_only: bool = False) -> list[ElicitItem]:
        out = [i for i in [await self._sweep(i) for i in await self.store.items()] if i]
        return [i for i in out if i.status == "pending"] if pending_only else out

    async def get(self, item_id: str) -> ElicitItem:
        found = await self.store.get(item_id)
        item = await self._sweep(found) if found else None
        if item is None:
            raise ItemNotFound(f"no Inbox question {item_id}")
        return item

    # ---- owner decisions (Inbox)
    @staticmethod
    def _owner(session: Any) -> OwnerSession:
        if not isinstance(session, OwnerSession):
            raise NotOwner("only the owner can answer an Inbox question")
        return session

    async def _decide(self, item: ElicitItem, action: str, content: dict[str, Any] | None,
                      via: str) -> ElicitItem:
        done = await self.store.move(item.id, ["pending"], {
            "status": "answered" if action == "accept" else "declined", "action": action,
            "answer": content, "answered_via": via,
            "answered_at": self.clock.now().isoformat(),
            # the retry gets its own window, counted from the answer
            "expires_at": (self.clock.now() + ANSWER_TTL).isoformat()})
        if done is None:
            raise ItemClosed(f"question {item.id} is no longer waiting for an answer")
        return done

    def _checked(self, item: ElicitItem, content: Mapping[str, Any] | None
                 ) -> dict[str, Any] | None:
        if item.status != "pending":
            raise ItemClosed(f"question {item.id} is {item.status}")
        if item.mode == "url":
            if content:
                raise AnswerInvalid("a link question takes no fields")
            return None
        return validate_answer(item.schema or {}, content or {})

    async def answer(self, item_id: str, content: Mapping[str, Any] | None = None, *,
                     session: OwnerSession) -> ElicitItem:
        """Accept: form fields, or (URL mode) "I opened the link and finished there"."""
        who = self._owner(session)
        item = await self.get(item_id)
        return await self._decide(item, "accept", self._checked(item, content),
                                  f"inbox:{who.channel}")

    async def decline(self, item_id: str, *, session: OwnerSession) -> ElicitItem:
        who = self._owner(session)
        item = await self.get(item_id)
        if item.status != "pending":
            raise ItemClosed(f"question {item.id} is {item.status}")
        return await self._decide(item, "decline", None, f"inbox:{who.channel}")

    # ---- relay to the AI client (first_party / curated + owner toggle only)
    async def set_relay(self, inst: InstanceView, on: bool, *, session: OwnerSession) -> None:
        self._owner(session)
        if on and inst.trust not in RELAY_TRUST:
            raise RelayNotAllowed(
                f"questions from {inst.title} stay in the Inbox: relay to AI clients is only "
                "for built-in and curated connectors")
        await self.store.set_relay(inst.id, on)

    async def relay_allowed(self, inst: InstanceView) -> bool:
        return inst.trust in RELAY_TRUST and await self.store.relay_on(inst.id)

    async def input_request(self, item: ElicitItem, inst: InstanceView, principal: Principal,
                            *, can_elicit: bool) -> InputRequest | None:
        """The question for the calling client (``ToolResult.input_required``), or None
        (Inbox only). Every condition of ADR 0036 point 6 is checked here, at build time."""
        if self.signer is None or item.status != "pending" or item.mode != "form" \
                or item.instance_id != inst.id or not principal.is_owner \
                or item.principal_id != principal.principal_id \
                or item.connection_id != str(principal.connection_id) \
                or not can_elicit or not await self.relay_allowed(inst):
            return None
        exp = int((self.clock.now() + RELAY_STATE_TTL).timestamp())
        state = self.signer.sign({"k": "upstream_elicit", "item": item.id,
                                  "pid": principal.principal_id,
                                  "conn": str(principal.connection_id), "exp": exp})
        return InputRequest(
            mode="form", message=frame(inst.title, item.message),  # the instance asks
            request_state=state, inbox_item=item.id,
            schema=item.schema or {"type": "object", "properties": {}})

    async def relay_request(self, item: ElicitItem, inst: InstanceView, principal: Principal,
                            client_capabilities: Mapping[str, Any] | None
                            ) -> types.InputRequiredResult | None:
        """The same question as a wire-shaped ``InputRequiredResult`` (2026-07-28)."""
        req = await self.input_request(item, inst, principal,
                                       can_elicit=client_supports_form(client_capabilities))
        return to_input_required(req) if req is not None else None

    def state_item(self, request_state: str) -> str | None:
        """The item id a ``requestState`` of ours names (unverified beyond the signature)."""
        data = self.signer.unsign(request_state) if self.signer and request_state else None
        return str(data.get("item")) if data and data.get("k") == "upstream_elicit" else None

    async def accept_response(self, resp: InputResponse, *, inst: InstanceView,
                              principal: Principal) -> ElicitItem:
        """``CallContext.input_response`` of the retried call (see ``accept_relayed``)."""
        raw: dict[str, Any] = {"action": resp.action}
        if resp.content is not None:
            raw["content"] = dict(resp.content)
        return await self.accept_relayed(resp.request_state, {INPUT_KEY: raw}, inst=inst,
                                         principal=principal)

    async def accept_relayed(self, request_state: str, input_responses: Mapping[str, Any] | None,
                             *, inst: InstanceView, principal: Principal) -> ElicitItem:
        """The client's retry of a relayed question. Stores the owner's answer for the call;
        the caller then makes the upstream call again and the session hands it over.
        The one case where an MCP principal answers: the owner's own connection, for a
        question relayed to it under a signed ``requestState`` (ADR 0036 points 4 and 6)."""
        data = self.signer.unsign(request_state) if self.signer and request_state else None
        if not data or data.get("k") != "upstream_elicit":
            raise RelayStateRejected("requestState is not ours")
        if int(data.get("exp", 0)) < int(self.clock.now().timestamp()):
            raise RelayStateRejected("requestState expired")
        if not principal.is_owner or data.get("pid") != principal.principal_id \
                or data.get("conn") != str(principal.connection_id):
            raise RelayStateRejected("requestState belongs to another principal")
        item = await self.get(str(data.get("item")))
        if item.instance_id != inst.id or item.connection_id != str(principal.connection_id):
            raise RelayStateRejected("requestState is for another connector")
        if not await self.relay_allowed(inst):
            raise RelayNotAllowed("relay to AI clients is off for this connector")
        raw: Any = (input_responses or {}).get(INPUT_KEY)
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump(by_alias=True, exclude_none=True, mode="json")
        if not isinstance(raw, Mapping):
            raise AnswerInvalid("no answer to the question")
        if item.status in DECIDED:
            # The owner decided in the Inbox while the client was still showing the
            # question: that decision stands, whatever the client sent, and the call goes
            # ahead to hand it over.
            return item
        action = raw.get("action")
        try:
            if action == "accept":
                return await self._decide(item, "accept",
                                          self._checked(item, raw.get("content")), "client")
            if action == "decline":
                return await self._decide(item, "decline", None, "client")
        except ItemClosed:
            now = await self.get(item.id)  # decided in the Inbox between the two reads
            if now.status in DECIDED:
                return now
            raise
        return item  # cancel: the question keeps waiting in the Inbox


def to_input_required(req: InputRequest) -> types.InputRequiredResult:
    """``InputRequest`` (form mode) as the 2026-07-28 wire result."""
    return types.InputRequiredResult(
        input_requests={INPUT_KEY: types.ElicitRequest(params=types.ElicitRequestFormParams(
            message=req.message,
            requested_schema=req.schema or {"type": "object", "properties": {}}))},
        request_state=req.request_state)


def waiting_notice(inst: InstanceView, item_ids: Sequence[str]) -> ToolResult:
    """The core-written answer of a call that stopped at an owner question."""
    return ToolResult.text(
        "The service asked the owner a question in the SelfMCP Inbox "
        f"({', '.join(item_ids)}). Nothing was done yet. After the owner answers there, call "
        "this tool again with the same arguments.",
        structured={"status": "owner_input_required", "instance": inst.id,
                    "inbox_items": list(item_ids)})


GUEST_REASON = "asked during a guest call; guests cannot trigger owner questions yet"


class ElicitSession:
    """One upstream call. Answers questions the owner already answered for this very call;
    files every other question in the Inbox and tells the upstream ``cancel``. Always end
    with ``await finish(result)``: it uses up the answers handed over, or gives them back
    when the call stopped at a new question."""

    def __init__(self, relay: ElicitRelay, inst: InstanceView, tool: str,
                 args: dict[str, Any], ctx: CallContext) -> None:
        self.relay = relay
        self.inst = inst
        self.tool = tool
        self.args = args
        self.ctx = ctx
        self.filed: list[ElicitItem] = []
        self.handed: list[ElicitItem] = []  # answers given to the upstream in this call
        self.refused: list[str] = []
        self.guest_blocked = False
        self._full = False
        self._settled = False
        self._lock = asyncio.Lock()

    def _parse(self, p: Mapping[str, Any]) -> tuple[Mode, str, dict[str, Any] | None,
                                                    str | None, str | None]:
        relay = self.relay
        message = p.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE:
            raise QuestionRefused("question text missing or too long")
        mode = p.get("mode", "form")
        try:
            check_setup_text(message, server_hosts=relay.server_hosts)
            if mode == "url":
                url, host = check_url(p.get("url"), relay.server_hosts)
                if relay.scrubber.scrub(url) != url:
                    raise QuestionRefused("link carries a credential")
                return "url", message, None, url, host
            if mode != "form":
                raise QuestionRefused("unknown elicitation mode")
            schema = check_form_schema(p.get("requestedSchema", p.get("requested_schema")))
            texts = form_texts(schema)
            for text in texts:
                check_setup_text(text, server_hosts=relay.server_hosts)
        except SetupTextRejected as exc:
            raise QuestionRefused(str(exc)) from None
        if _SENSITIVE.search(" \n ".join([message, *texts]).casefold()):
            raise QuestionRefused("secrets are never asked in form mode")
        # Form text is stored and shown as sent (choices must match the upstream's), so a
        # form that contains a secret-looking value is refused instead of being rewritten.
        if any(relay.scrubber.scrub(t) != t for t in texts):
            raise QuestionRefused("form text contains a secret-looking value")
        return "form", message, schema, None, None

    async def on_elicit(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Answer one upstream ``elicitation/create`` (wire-shaped params)."""
        async with self._lock:
            return await self._on_elicit(params)

    async def _note_refused(self, base: Mapping[str, Any], mode: Any, reason: str) -> None:
        """A closed entry without the upstream's text: the owner sees that it tried."""
        self.refused.append(reason)
        log.info("upstream question refused", extra={"fields": {
            "upstream": self.inst.id, "reason": reason}})
        shown = [i for i in await self.relay.items() if i.instance_id == self.inst.id]
        if len(shown) < 3 * MAX_PENDING_PER_INSTANCE:
            await self.relay.store.put(ElicitItem(
                **{**base, "id": "q_" + _secrets.token_hex(8)},
                mode="url" if mode == "url" else "form",
                message="", bind="", status="refused", reason=reason))

    @staticmethod
    def _reply(item: ElicitItem) -> dict[str, Any]:
        out: dict[str, Any] = {"action": item.action or "decline"}
        if item.action == "accept" and item.mode == "form":
            out["content"] = item.answer or {}
        return out

    async def _on_elicit(self, params: Mapping[str, Any]) -> dict[str, Any]:
        relay, inst, p = self.relay, self.inst, self.ctx.principal
        now = relay.clock.now()
        base: dict[str, Any] = dict(
            instance_id=inst.id, title=inst.title,
            trust=str(inst.trust), tool=self.tool, call_id=self.ctx.call_id,
            principal_id=p.principal_id, connection_id=str(p.connection_id),
            asked_by="owner" if p.is_owner else "guest", client=_clean_label(p.client_label),
            created_at=now, expires_at=now + ITEM_TTL)
        if not p.is_owner:
            # Guest elicitation is undefined before M7: nothing is filed, nothing can be
            # answered into a guest's call, and guests cannot use up the owner's cap.
            self.guest_blocked = True
            await self._note_refused(base, params.get("mode"), GUEST_REASON)
            return {"action": "decline"}
        try:
            mode, message, schema, url, host = self._parse(params)
        except QuestionRefused as exc:
            await self._note_refused(base, params.get("mode"), str(exc))
            return {"action": "decline"}
        question = {"mode": mode, "message": message, "schema": schema, "url": url}
        bind = _bind(inst.id, self.tool, self.args, p, question)
        for mine in self.handed:  # the same question twice within this call
            if mine.bind == bind:
                return self._reply(mine)
        same = [i for i in [await relay._sweep(i) for i in await relay.store.items(bind=bind)]
                if i is not None]
        for item in same:  # the owner decided for this very call: hand it over
            if item.status in ("answered", "declined"):
                # atomic: of two racing retries only one gets the answer. It stays
                # ``handed`` until ``finish`` knows how the call ended.
                done = await relay.store.move(item.id, [item.status], {
                    "status": "handed", "handed_at": now.isoformat()})
                if done is not None:
                    self.handed.append(done)
                    return self._reply(done)
        for item in same:
            if item.status == "pending":  # asked again before the owner answered
                self.filed.append(item)
                return {"action": "cancel"}
        await relay.items()  # sweep, so expired questions do not count against the cap
        base.update(mode=mode, message=relay.scrubber.scrub(message), schema=schema,
                    url=url, host=host, bind=bind, status="pending")
        closed = len(same)
        for n in range(closed, closed + 8):
            # The id follows from the call and question (plus how often it was asked), so
            # two processes filing the same question at once end up with one item.
            item = ElicitItem(**base, id="q_" + hashlib.sha256(
                f"{bind}:{n}".encode()).hexdigest()[:16])
            res = await relay.store.add_pending(item, MAX_PENDING_PER_INSTANCE)
            if res == "full":
                self._full = True
                self.refused.append("too many unanswered questions")
                return {"action": "decline"}
            if res == "exists":
                other = await relay.store.get(item.id)
                if other is None or other.status != "pending" or other.bind != bind:
                    continue  # an older, closed question holds this id
                self.filed.append(other)
                return {"action": "cancel"}
            self.filed.append(item)
            if relay.on_new is not None:
                try:
                    await relay.on_new(NewQuestion(item.id, inst.id, inst.title, mode))
                except Exception:
                    log.warning("elicit relay: on_new hook failed", exc_info=True)
            return {"action": "cancel"}
        self.refused.append("could not file the question")
        return {"action": "decline"}

    async def callback(self, context: Any, params: Any) -> types.ElicitResult:
        """``mcp.client`` ``ElicitationFnT`` (both eras)."""
        raw = params.model_dump(by_alias=True, exclude_none=True, mode="json")
        out = await self.on_elicit(raw)
        return types.ElicitResult(action=out["action"], content=out.get("content"))

    async def settle(self) -> None:
        """Close the answers this call was handed. The call ended (no new question filed):
        they are used up and wiped. It stopped at a new question, or the Inbox was full:
        they go back to waiting, so the retry gets them again without the owner."""
        async with self._lock:
            if self._settled:
                return
            self._settled = True
            keep = bool(self.filed) or self._full
            for item in self.handed:
                await self.relay.store.move(
                    item.id, ["handed"],
                    _unhand(item) if keep else {"status": "delivered", "answer": None,
                                                "handed_at": None})

    async def finish(self, result: ToolResult) -> ToolResult:
        """What the calling tool returns: the upstream's result, or the Inbox notice."""
        await self.settle()
        if self.guest_blocked or (self.filed and not self.ctx.principal.is_owner):
            return ToolResult.text(
                f"{self.inst.title} is waiting for its owner and cannot finish this now.",
                structured={"status": "owner_input_required", "instance": self.inst.id})
        if not self.filed:
            return result
        # an upstream may repeat its question within one call: one item, named once
        asked = list({i.id: i for i in self.filed}.values())
        notice = waiting_notice(self.inst, [i.id for i in asked])
        # Relay to the calling client (ADR 0036 point 6, ADR 0044): one question, a client
        # that can be asked, and not the question this very call already carried an answer
        # for (a client that answered ``cancel`` or lost the answer is not asked in a loop).
        resp = self.ctx.input_response
        if len(asked) == 1 and self.ctx.can_elicit and not (
                resp is not None
                and self.relay.state_item(resp.request_state) == asked[0].id):
            notice.input_required = await self.relay.input_request(
                asked[0], self.inst, self.ctx.principal, can_elicit=True)
        return notice

    @property
    def waiting(self) -> bool:
        """The upstream was told to wait for the owner (a filed question or a guest call):
        what it does next, including failing, is the expected end of this call."""
        return bool(self.filed) or self.guest_blocked

    async def relay_request(self, client_capabilities: Mapping[str, Any] | None
                            ) -> types.InputRequiredResult | None:
        """Form elicitation for the calling client when exactly one question was filed and
        relay is permitted for this instance; otherwise None (use ``finish``)."""
        await self.settle()
        if len(self.filed) != 1:
            return None
        return await self.relay.relay_request(self.filed[0], self.inst, self.ctx.principal,
                                              client_capabilities)


# ------------------------------------------------------------------ wiring + CLI

# The session of the upstream call running in this task. ``ConnectorInstanceProvider.call``
# sets it around the transport call; a transport that can receive upstream questions
# (``RemoteUpstream``) reads it, so the ``ToolProvider.call`` contract stays unchanged.
current_session: contextvars.ContextVar[ElicitSession | None] = contextvars.ContextVar(
    "selfmcp_elicit_session", default=None)


_relays: weakref.WeakKeyDictionary[AppContext, ElicitRelay] = weakref.WeakKeyDictionary()
_notices: set[asyncio.Task[Any]] = set()

QuestionNotifier = Callable[[NewQuestion], Awaitable[Any]]


def background_on_new(deliver: Callable[[], QuestionNotifier | None]
                      ) -> Callable[[NewQuestion], Awaitable[None]]:
    """An ``on_new`` hook that tells the owner's notify sinks about a new question
    without holding the upstream call: a slow or failing sink must not delay the answer
    the upstream is waiting for. ``deliver`` is looked up per question (None = no sinks)."""
    async def on_new(q: NewQuestion) -> None:
        fn = deliver()
        if fn is None:
            return

        async def go() -> None:
            try:
                await fn(q)
            except Exception:
                log.warning("inbox question notification failed", exc_info=True,
                            extra={"fields": {"upstream": q.instance_id}})

        task = asyncio.get_running_loop().create_task(go(), name="inbox-question-notice")
        _notices.add(task)
        task.add_done_callback(_notices.discard)

    return on_new


SHUTDOWN_NOTICE_WAIT_S = 10.0


async def drain_notices(timeout_s: float | None = None) -> None:
    """Wait for question notifications still in flight (shutdown, tests). With a timeout,
    what is not sent by then is cancelled, so shutdown never hangs on a slow sink."""
    tasks = list(_notices)
    if not tasks:
        return
    _, late = await asyncio.wait(tasks, timeout=timeout_s)
    for t in late:
        t.cancel()
    if late:
        await asyncio.gather(*late, return_exceptions=True)


async def _drain_at_shutdown() -> None:
    await drain_notices(SHUTDOWN_NOTICE_WAIT_S)


def _notify_lookup(ctx: AppContext) -> Callable[[], QuestionNotifier | None]:
    def lookup() -> QuestionNotifier | None:
        from selfmcp_server import connectors

        try:
            svc = connectors.get_module(ctx).notify
        except KeyError:  # connectors module not registered
            return None
        if svc is None:
            return None

        async def send(q: NewQuestion) -> Any:
            # ids only reach the sinks: the title is core's, the link is the Inbox (#24)
            return await svc.inbox_question(about=q.instance_id)

        return send

    return lookup


def get_relay(ctx: AppContext) -> ElicitRelay:
    """The process-wide relay (Postgres unless the gateway runs on memory / fakes)."""
    if ctx not in _relays:
        from selfmcp_server.auth.crypto import ServerKey
        from selfmcp_server.gateway.settings import GatewaySettings

        mode = GatewaySettings().store
        memory = mode == "memory" or (mode == "auto" and ctx.settings.use_fakes)
        store: ElicitStore = MemoryElicitStore() if memory \
            else PgElicitStore(lambda: ctx.engine)
        host = urlsplit(ctx.settings.public_url).hostname
        _relays[ctx] = ElicitRelay(
            store, clock=ctx.clock, server_hosts=[host] if host else [],
            signer=ServerKey(ctx.settings.secrets_dir / "server.key"),
            on_new=background_on_new(_notify_lookup(ctx)))
    return _relays[ctx]


@dataclass
class _Inst:
    id: str
    title: str
    trust: str
    ns: str = ""


InstanceLookup = Callable[[str], Awaitable[InstanceView | None]]


def _connector_lookup(ctx: AppContext) -> InstanceLookup:
    async def lookup(ref: str) -> InstanceView | None:
        from selfmcp_server.connectors import module_source

        async with module_source(ctx)() as mod:
            for inst in await mod.registry.instances():
                if ref in (inst.id, inst.ns):
                    return _Inst(inst.id, inst.title, inst.trust, inst.ns)
        return None

    return lookup


def _print_item(item: ElicitItem) -> str:
    lines = [f"{item.id}  [{item.status}]  {item.created_at:%Y-%m-%d %H:%M} UTC",
             f"  from: {item.title} ({item.instance_id}, {item.trust}), tool {item.tool}",
             "  asked during: " + ("a GUEST call" if item.asked_by == "guest"
                                   else "your own call")
             + (f" from {item.client!r}" if item.client else "")
             + f" (connection {item.connection_id[:8]})"]
    if item.status == "refused":
        return "\n".join([*lines, f"  refused, not shown: {item.reason}"])
    lines.append(f"  {frame(item.title, item.message)}")
    if item.mode == "url":
        lines += [f"  opens: {item.host}", f"  link:  {item.url}"]
    for name, p in ((item.schema or {}).get("properties") or {}).items():
        req = " (required)" if name in (item.schema or {}).get("required", []) else ""
        opts = _options(p) or _options(p.get("items") or {})
        lines.append(f"  - {name}: {p.get('type')}{req}"
                     + (f" one of {opts}" if opts else "")
                     + (f" - {p['title']}" if isinstance(p.get("title"), str) else ""))
    return "\n".join(lines)


def build_cli(ctx: AppContext, relay: Callable[[], ElicitRelay] | None = None,
              instances: InstanceLookup | None = None) -> typer.Typer:
    """``selfmcp inbox list|show|answer|decline|relay`` (the panel Inbox replaces it in M3).
    Running the CLI on the server host is the owner session of alpha."""
    app = typer.Typer(no_args_is_help=True,
                      help="Questions connectors asked the owner (upstream elicitations).")
    get = relay or (lambda: get_relay(ctx))
    find = instances or _connector_lookup(ctx)
    owner = OwnerSession("cli")

    def run(fn: Callable[[], Awaitable[T]]) -> T:
        async def wrapped() -> T:
            try:
                return await fn()
            except RelayError as exc:
                raise typer.BadParameter(str(exc)) from exc
            finally:
                if ctx._engine is not None:
                    await ctx._engine.dispose()

        return asyncio.run(wrapped())

    @app.command("list")
    def list_cmd(all_: Annotated[bool, typer.Option("--all", help="Include closed")] = False,
                 as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
        """Questions waiting for the owner."""
        items = run(lambda: get().items(pending_only=not all_))
        if as_json:
            typer.echo(json.dumps([i.view() for i in items], indent=2))
        else:
            typer.echo("\n".join(_print_item(i) for i in items) or "No questions.")

    @app.command()
    def show(item_id: str) -> None:
        """One question in full."""
        typer.echo(_print_item(run(lambda: get().get(item_id))))

    @app.command()
    def answer(
        item_id: str,
        set_: Annotated[list[str] | None, typer.Option(
            "--set", help="FIELD=VALUE (repeat); lists as a,b")] = None,
        json_: Annotated[str | None, typer.Option("--json", help="All fields as JSON")] = None,
        done: Annotated[bool, typer.Option(
            "--done", help="Link question: I opened the link and finished there")] = False,
    ) -> None:
        """Answer a question; the connector gets it when the same call is made again."""
        async def go() -> ElicitItem:
            item = await get().get(item_id)
            if item.mode == "url":
                if not done or set_ or json_:
                    raise AnswerInvalid("a link question is answered with --done")
                return await get().answer(item_id, session=owner)
            try:
                content: Any = json.loads(json_) if json_ else {}
            except json.JSONDecodeError:
                raise AnswerInvalid("--json is not valid JSON") from None
            if not isinstance(content, dict):
                raise AnswerInvalid("answer must be an object")
            for pair in set_ or []:
                k, sep, v = pair.partition("=")
                if not sep or not k.strip():
                    raise AnswerInvalid(f"--set: expected FIELD=VALUE, got {pair!r}")
                content[k.strip()] = coerce_field(item.schema or {}, k.strip(), v)
            return await get().answer(item_id, content, session=owner)

        typer.echo(f"{run(go).id}: answered")

    @app.command()
    def decline(item_id: str) -> None:
        """Refuse to answer; the connector is told so on the next call."""
        typer.echo(f"{run(lambda: get().decline(item_id, session=owner)).id}: declined")

    @app.command("relay")
    def relay_cmd(
        instance: Annotated[str, typer.Argument(help="Instance id or namespace")],
        on: Annotated[bool, typer.Option("--on/--off")] = False,
    ) -> None:
        """Let a built-in or curated connector ask through the AI client (off by default)."""
        async def go() -> str:
            inst = await find(instance)
            if inst is None:
                raise ItemNotFound(f"no connector instance {instance}")
            await get().set_relay(inst, on, session=owner)
            return f"{inst.id}: relay to AI clients {'on' if on else 'off'}"

        typer.echo(run(go))

    return app


def register(ctx: AppContext) -> None:
    """Adds the ``inbox`` CLI group and sends out pending "new question" notifications at
    shutdown. Called from ``gateway.register`` (shared change)."""
    ctx.add_cli(build_cli(ctx), "inbox")
    ctx.on_shutdown(_drain_at_shutdown)


__all__ = ["ElicitItem", "ElicitRelay", "ElicitSession", "ElicitStore", "MemoryElicitStore",
           "NewQuestion", "OwnerSession", "PgElicitStore", "background_on_new", "build_cli",
           "current_session", "drain_notices", "get_relay", "register", "to_input_required",
           "waiting_notice"]

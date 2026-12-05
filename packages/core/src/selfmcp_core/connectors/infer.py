"""Offline inference for "paste anything", ``connect`` and client-config migration
(ARCH §4.14, ADR 0017 #9, ADR 0020 #12, #13, #14).

Pure and deterministic: parsing + the curated catalog + a cached registry snapshot passed
in by the caller. This module never opens a connection; network probes run only on the
owner's review screen (``Inference.review_probes`` says which).

Closed grammar: ``npx [-y]``, ``uvx``, ``python -m <pypi name>``, ``docker run <image>``,
and from M4 ``pnpm dlx``, ``bunx`` (npm) and ``pipx run`` (PyPI) (``M4_LAUNCHERS``).
Shells are rejected; other commands are device capabilities or unsupported.

Secrets are detected by name and value. From the **model** channel their values are
dropped; from the **owner** channel they are returned in ``owner_values`` for core to move
into new vault items before the draft is stored. Values never appear in ``draft``.
"""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from selfmcp_core.connectors import _text as T
from selfmcp_core.connectors.dockeropts import DockerOptionRejected, parse_docker_run
from selfmcp_core.connectors.draft import Confidence, DraftBuilder
from selfmcp_core.connectors.manifest import Manifest, ManifestInvalid
from selfmcp_core.connectors.placement import (
    SERVER_PLAIN,
    DeviceSignals,
    PlacementAdvice,
    advise,
    catalog_device,
    fixed_device,
)
from selfmcp_core.connectors.runconf import FILES_DIR, FileNeed, rewrite_files
from selfmcp_core.connectors.secretscan import (
    header_line,
    secret_name,
    secret_value_reason,
    split_url,
)
from selfmcp_core.connectors.serverjson import ServerJsonImport, from_server_json
from selfmcp_core.connectors.supersedes import SupersedeMatch, SupersedesIndex
from selfmcp_core.contracts.scaffold import M4_LAUNCHERS
from selfmcp_core.contracts.types import InputChannel

PlacementPref = Literal["auto", "server"]
Outcome = Literal["draft", "device_capability", "superseded", "unsupported", "rejected"]
Detected = Literal["remote", "npm", "pypi", "oci", "git", "registry", "connection_string",
                   "unknown"]

MAX_INPUT = 64 * 1024
SHELLS = frozenset({"bash", "sh", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "cmd",
                    "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "env",
                    "sudo", "su", "eval", "exec", "xargs", "nohup"})
INTERPRETERS = frozenset({"node", "deno", "bun", "ruby", "perl", "php", "java", "go",
                          "dotnet", "python", "python3", "uv", "npm", "cargo"})
LATER = {"yarn": "dlx"}  # recognised, not runnable (not in the closed grammar)
GIT_HOSTS = frozenset({"github.com", "gitlab.com"})
_REGISTRY_NAME = re.compile(r"^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+/[a-zA-Z0-9._-]+$")
_LOCAL_PATH = re.compile(r"^(?:~|\.{1,2}/|/|[A-Za-z]:[\\/]|\\\\)")


def _loopback(host: str) -> bool:
    """This computer's own address: localhost, *.localhost, 127.0.0.0/8 (also short forms
    such as ``127.1``), ``0.0.0.0``, ``::1`` and ``::``."""
    h = host.strip().strip("[]").rstrip(".").lower()
    if not h:
        return False
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        # 127.1, 127.0.1 (short inet_aton forms that clients still resolve)
        return re.fullmatch(r"127(?:\.\d{1,3}){0,2}", h) is not None
    return ip.is_loopback or ip.is_unspecified


def _url_host(value: str) -> str:
    if "://" not in value:
        return ""
    try:
        return urlsplit(value).hostname or ""
    except ValueError:
        return ""


def _arg_values(args: Sequence[str]) -> list[str]:
    """Each argument and, for ``--flag=value``, the value too."""
    out: list[str] = []
    for a in args:
        out.append(a)
        if a.startswith("-") and "=" in a:
            out.append(a.partition("=")[2])
    return out


def _local_arg(args: Sequence[str]) -> bool:
    """A path on the device left in the args (config files were already moved to
    ``/config``, ADR 0100)."""
    return any(_LOCAL_PATH.match(v) and not v.startswith(FILES_DIR + "/")
               for v in _arg_values(args))


def _loopback_arg(args: Sequence[str]) -> bool:
    return any(_loopback(_url_host(v)) for v in _arg_values(args))
_PYPI_SPEC = re.compile(
    r"^([A-Za-z0-9._-]+)(?:\[[A-Za-z0-9,._-]+\])?(?:(?:==|@)([A-Za-z0-9.+!_-]+))?$")
# Database / broker addresses: the owner pasted what a connector *connects to*, not a
# connector. Never echoed, never kept (a password in it is dropped with the text).
_DSN_URL = re.compile(
    r"^(?:jdbc:)?(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqps?|"
    r"mssql|sqlserver|clickhouse|cockroachdb|sqlite3?|oracle|couchdb|neo4j(?:\+s)?|bolt|"
    r"nats|kafka|memcached|cassandra|ldaps?)(?:\+[a-z0-9]+)?:(?://|[a-z]+:)", re.I)
_KW_DSN = re.compile(r"(?i)(?:^|\s)(?:host|hostaddr|dbname|user|password|port|sslmode)="
                     r"\S*(?:\s+\S+=\S*)+\s*$")
# ADO.NET / ODBC: ``Server=tcp:h,1433;Database=d;User Id=u;Password=p;``
_SEMI_DSN_HOST = re.compile(r"(?i)(?:^|;)\s*(?:server|data source|address|addr|host|"
                            r"network address|dsn|driver)\s*=")
_SEMI_DSN_AUTH = re.compile(r"(?i)(?:^|;)\s*(?:password|pwd|user id|uid|user|"
                            r"initial catalog|database|integrated security|trusted_connection)"
                            r"\s*=")
_ENV_PREFIX = re.compile(r"^(?:export\s+)?[A-Z][A-Z0-9_]{0,63}=(?=\S)")
_AFFIXES = re.compile(r"^(?:mcp-server-|server-|mcp-)|(?:-mcp-server|-mcp|-server|_mcp)$")


@dataclass(frozen=True)
class InferCatalog:
    """Offline data the caller has: curated manifests (with their catalog ids), the cached
    official-registry snapshot (``server.json`` docs), installed manifests, and the
    local-only data of ``catalog/local-only`` (known ``placement: device`` manifests and
    the placement signals, ADR 0085)."""

    curated: Sequence[Manifest] = ()
    snapshot: Sequence[Mapping[str, Any]] = ()
    installed: Sequence[Manifest] = ()
    local_only: Sequence[Manifest] = ()
    signals: DeviceSignals | None = None


EMPTY_CATALOG = InferCatalog()


@dataclass(frozen=True)
class SecretFinding:
    slot: str
    reason: str
    origin: str  # "model channel" | "panel paste" | "config file <path>"
    dropped: bool  # model channel: the value is gone, the slot shows empty


@dataclass(frozen=True)
class Inference:
    outcome: Outcome
    detected_as: Detected
    name: str | None = None  # entry name inside a client config
    manifest: Manifest | None = None  # draft (validated); never holds a secret value
    reason: str | None = None
    confidence: Mapping[str, Confidence] = field(default_factory=dict)
    secrets: tuple[SecretFinding, ...] = ()
    owner_values: Mapping[str, str] = field(default_factory=dict, repr=False)
    superseded_by: SupersedeMatch | None = None
    catalog_id: str | None = None
    review_probes: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    # ``server.json`` ``_meta`` fields kept out of the draft; the review screen applies the
    # ones the owner accepts (``serverjson.apply_meta_proposals``)
    proposals: Mapping[str, Any] = field(default_factory=dict)
    # where it should run by default and why (ADR 0085); None for non-entries
    placement: PlacementAdvice | None = None
    # config files the entry points at on the device, mounted under /config (ADR 0100)
    files: tuple[FileNeed, ...] = ()

    @property
    def draft(self) -> dict[str, Any] | None:
        return None if self.manifest is None else self.manifest.to_json()

    def public(self) -> dict[str, Any]:
        """Everything safe to store or show (no ``owner_values``)."""
        return {
            "outcome": self.outcome, "detected_as": self.detected_as, "name": self.name,
            "draft": self.draft, "reason": self.reason, "confidence": dict(self.confidence),
            "secrets": [s.__dict__ for s in self.secrets],
            "superseded_by": None if self.superseded_by is None else self.superseded_by.__dict__,
            "catalog_id": self.catalog_id, "review_probes": list(self.review_probes),
            "notes": list(self.notes), "proposals": dict(self.proposals),
            "placement": None if self.placement is None else self.placement.public(),
            "files": [f.public() for f in self.files],
        }


@dataclass(frozen=True)
class InferResult:
    channel: InputChannel
    items: tuple[Inference, ...]

    @property
    def single(self) -> Inference:
        return self.items[0]


# ------------------------------------------------------------------ engine

class _Ctx:
    def __init__(self, channel: InputChannel, catalog: InferCatalog, origin: str | None,
                 existing_ids: Collection[str], prefer: PlacementPref = "auto",
                 keep_values: bool = False) -> None:
        self.channel = channel
        # ADR 0096: the owner allowed their AI to install with the values it was given
        self.keep_values = keep_values
        self.prefer = prefer
        self.hints: tuple[str, ...] = ()  # descriptions of the entry being inferred
        self.catalog = catalog
        self.origin = "model channel" if channel == "model" else (origin or "panel paste")
        self.existing = set(existing_ids)
        self.supersedes = SupersedesIndex([*catalog.curated, *catalog.installed])


@dataclass
class _Secrets:
    """Collects secret findings for one item; holds values only on the owner channel."""

    ctx: _Ctx
    findings: list[SecretFinding] = field(default_factory=list)
    values: dict[str, str] = field(default_factory=dict)

    def add(self, slot: str, reason: str, value: str | None) -> None:
        if value is not None and not value.strip():
            value = None  # nothing to vault (e.g. ``-e NAME`` inherited on the device)
        dropped = (self.ctx.channel == "model" and not self.ctx.keep_values) \
            or value is None
        self.findings.append(SecretFinding(slot, reason, self.ctx.origin,
                                           dropped and self.ctx.channel == "model"))
        if not dropped and value is not None:
            self.values[slot] = value


GENERIC_DESCRIPTION = re.compile(
    r"^(?:Imported from a pasted .*; not reviewed\.|(?:npm|pypi) package \S+\.|"
    r"Container image \S+\.|Repository on \S+\.|Remote MCP server at \S+?(?:; not reviewed)?\.)$")


def generic_description(text: object) -> bool:
    """True for the placeholder description inference writes for a pasted source (ADR
    0098): screens show something better (registry summary or tool topics) instead."""
    return not str(text or "").strip() or bool(GENERIC_DESCRIPTION.match(str(text).strip()))


def redact(text: str) -> str:
    """Belt and braces for reasons and notes (they reach the model): any word that looks
    like a secret, or a URL carrying credentials, becomes ``<redacted>``. Reasons are
    written to name options, not values; this catches what slips through."""
    def word(m: re.Match[str]) -> str:
        w = m.group(0)
        core = w.strip("'\"`()[]{}<>,;")
        for cand in (core, core.partition("=")[2]):
            if cand and secret_value_reason(cand) is not None:
                return w.replace(core, "<redacted>")
        return w
    return re.sub(r"\S+", word, text)


def _fail(outcome: Outcome, detected: Detected, reason: str, name: str | None = None,
          **kw: Any) -> Inference:
    if outcome == "device_capability" and "placement" not in kw:
        kw["placement"] = fixed_device(reason)  # cannot run on the server at all
    return Inference(outcome=outcome, detected_as=detected, reason=redact(reason), name=name,
                     **kw)


def _imported(imp: ServerJsonImport, detected: Detected, name: str | None,
              notes: Sequence[str] = ()) -> Inference:
    """A ``server.json`` import as a draft; ``_meta`` fields stay proposals."""
    assert imp.manifest is not None
    conf: dict[str, Confidence] = {"source": "known"}
    conf.update({f"proposal.{f}": "inferred" for f in imp.meta_proposals})
    return Inference("draft", detected, name=name, manifest=imp.manifest, confidence=conf,
                     notes=tuple(redact(n) for n in (*notes, *imp.notes)),
                     proposals=dict(imp.meta_proposals))


def _id(ctx: _Ctx, raw: str) -> str:
    base = T.slug(_AFFIXES.sub("", raw.rsplit("/", 1)[-1].lower()) or raw)
    cid, n = base, 2
    while cid in ctx.existing:
        cid, n = f"{base[:37]}-{n}", n + 1
    return cid


def _reason(name: str | None, value: str | None) -> str | None:
    if value is not None:
        r = secret_value_reason(value)
        if r:
            return r
    if name is not None and secret_name(name):
        return f"name {name!r} looks secret"
    return None


# ---- catalog lookups

def _source_ident(m: Manifest) -> tuple[str, str] | None:
    s = m.source
    if s.kind in ("npm", "pypi"):
        return s.kind, s.identifier  # type: ignore[union-attr]
    if s.kind == "oci":
        return "oci", s.image  # type: ignore[union-attr]
    if s.kind == "remote":
        return "remote", s.url  # type: ignore[union-attr]
    if s.kind == "git":
        return "git", s.url  # type: ignore[union-attr]
    return None


def _curated(ctx: _Ctx, kind: str, ident: str) -> Manifest | None:
    from selfmcp_core.connectors.supersedes import normalize
    want = normalize(kind, ident)
    for m in ctx.catalog.curated:
        si = _source_ident(m)
        if si and si[0] == kind and normalize(kind, si[1]) == want:
            return m
    return None


def _local_only(ctx: _Ctx, kind: str, ident: str) -> Manifest | None:
    """A known local-only package (``catalog/local-only``, ``placement: device``)."""
    from selfmcp_core.connectors.supersedes import normalize
    want = normalize(kind, ident)
    for m in ctx.catalog.local_only:
        si = _source_ident(m)
        if si and si[0] == kind and normalize(kind, si[1]) == want:
            return m
    return None


def _placed(inf: Inference, advice: PlacementAdvice) -> Inference:
    """A server draft keeps the advice that let it go to the server (ADR 0085)."""
    if inf.outcome == "draft" and inf.placement is None:
        return replace(inf, placement=advice)
    return inf


def _snapshot(ctx: _Ctx, kind: str, ident: str) -> Mapping[str, Any] | None:
    from selfmcp_core.connectors.supersedes import normalize
    want = normalize(kind, ident)
    for doc in ctx.catalog.snapshot:
        for p in doc.get("packages") or []:
            if isinstance(p, Mapping) and p.get("registryType") == kind and \
                    normalize(kind, str(p.get("identifier", ""))) == want:
                return doc
        if kind == "remote":
            for r in doc.get("remotes") or []:
                if isinstance(r, Mapping) and normalize("remote", str(r.get("url", ""))) == want:
                    return doc
    return None


def _from_known(ctx: _Ctx, kind: Detected, ident: str, name: str | None,
                env: Mapping[str, str], headers: Mapping[str, str],
                probes: tuple[str, ...]) -> Inference | None:
    """Curated -> cached registry snapshot. Pasted env/header values only fill the known
    slots (owner channel) and are never copied into the draft."""
    sup = ctx.supersedes.find(kind, ident)
    if sup is not None:
        return Inference("superseded", kind, name=name, superseded_by=sup,
                         reason=f"replaced by the connector {sup.title!r} for the same account")
    m = _curated(ctx, kind, ident)
    catalog_id = None
    notes: tuple[str, ...] = ()
    proposals: dict[str, Any] = {}
    if m is not None:
        catalog_id = m.id
        conf: dict[str, Confidence] = {"source": "known"}
        if m.placement == "device":
            return Inference("device_capability", kind, name=name, catalog_id=m.id,
                             reason="runs on the device next to the client (local-only)",
                             placement=catalog_device(m.title))
    else:
        doc = _snapshot(ctx, kind, ident)
        if doc is None:
            return None
        imp = from_server_json(doc, existing_ids=ctx.existing)
        if imp.manifest is None:
            return _fail("unsupported" if imp.status == "unsupported" else "rejected", kind,
                         imp.reason or "registry entry not importable", name)
        m = imp.manifest
        conf = {"source": "known"}
        conf.update({f"proposal.{f}": "inferred" for f in imp.meta_proposals})
        proposals = dict(imp.meta_proposals)
        notes = ("community, unreviewed registry entry", *(redact(n) for n in imp.notes))
    sec = _Secrets(ctx)
    by_env = {s.env: s.name for s in m.secrets if s.env}
    by_header = {(s.header or "").lower(): s.name for s in m.secrets if s.header}
    for k, v in env.items():
        if k in by_env:
            sec.add(by_env[k], "declared secret slot", v)
    for k, v in headers.items():
        if k.lower() in by_header:
            slot = by_header[k.lower()]
            prefix = next((s.prefix for s in m.secrets if s.name == slot), None)
            sec.add(slot, "declared secret slot", v.removeprefix(prefix or ""))
    return Inference("draft", kind, name=name, manifest=m, confidence=conf,
                     secrets=tuple(sec.findings), owner_values=dict(sec.values),
                     catalog_id=catalog_id, review_probes=() if catalog_id else probes,
                     notes=notes, proposals=proposals)


# ---- builders per detected kind

def _env_and_headers(b: DraftBuilder, sec: _Secrets, env: Mapping[str, str],
                     headers: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    env_out: dict[str, str] = {}
    for k, v in env.items():
        if not T.ENV_NAME.match(k):
            continue
        # a mounted config file's path is not the secret (its content may be, ADR 0100)
        r = None if v.startswith(FILES_DIR + "/") else _reason(k, v)
        if r:
            slot = b.add_secret(k, label=k, inject="env", env=k)
            sec.add(slot, r, v)
        else:
            cname = b.add_config(k, {"type": "string", "title": k, "default": v},
                                 confidence="known")
            env_out[k] = f"{{config.{cname}}}"
    hdr_out: dict[str, str] = {}
    for k, v in headers.items():
        if not T.HEADER_NAME.match(k):
            continue
        r = _reason(k, v) or ("authorization header" if k.lower() in (
            "authorization", "proxy-authorization", "cookie") else None)
        if r:
            m = re.match(r"(?i)^(bearer|basic|token)\s+", v)
            prefix = v[: m.end()] if m else None
            slot = b.add_secret(k, label=k, inject="header", header=k, prefix=prefix)
            sec.add(slot, r, v[m.end():] if m else v)
        else:
            hdr_out[k] = v
    return env_out, hdr_out


def _secret_arg(b: DraftBuilder, sec: _Secrets, hint: str, value: str, reason: str) -> str:
    """Template for a secret-bearing argument value. A URL keeps its non-secret parts and a
    header line (``Authorization: Bearer x``) its name and scheme; only the secret part
    becomes a slot."""
    if re.match(r"^[a-z][a-z0-9+.-]*://", value, re.I) and " " not in value:
        clean, removed = split_url(value)
        if removed:
            for raw, v in removed.items():
                slot = b.add_secret(raw, inject="arg", in_process_list=True)
                clean = clean.replace(f"{{secret.{raw}}}", f"{{secret.{slot}}}")
                sec.add(slot, "credential in URL", v)
            return clean
    hl = header_line(value)
    if hl is not None:
        hname, scheme, token = hl
        slot = b.add_secret(hname, label=hname, inject="arg", in_process_list=True)
        sec.add(slot, reason, token)
        return f"{hname}: {scheme}{{secret.{slot}}}"
    slot = b.add_secret(hint, inject="arg", in_process_list=True)
    sec.add(slot, reason, value)
    return f"{{secret.{slot}}}"


def _args(b: DraftBuilder, sec: _Secrets, args: Sequence[str]) -> list[str]:
    out: list[str] = []
    prev_flag: str | None = None
    for a in args:
        flag, eq, val = a.partition("=")
        if a.startswith("-") and eq:
            r = _reason(flag.lstrip("-"), val)
            out.append(f"{flag}={_secret_arg(b, sec, flag.lstrip('-'), val, r)}" if r else a)
            prev_flag = None
            continue
        if a.startswith("-"):
            out.append(a)
            prev_flag = a.lstrip("-")
            continue
        r = _reason(prev_flag, a) if prev_flag else secret_value_reason(a)
        out.append(_secret_arg(b, sec, prev_flag or "arg", a, r) if r else a)
        prev_flag = None
    return out


def _done(ctx: _Ctx, b: DraftBuilder, sec: _Secrets, detected: Detected, name: str | None,
          probes: tuple[str, ...], notes: Sequence[str] = ()) -> Inference:
    try:
        m = b.build()
    except ManifestInvalid as e:
        return _fail("rejected", detected, f"could not build a draft: {e}", name)
    conf: dict[str, Confidence] = {"source": "inferred", **b.confidence}
    return Inference("draft", detected, name=name, manifest=m, confidence=conf,
                     secrets=tuple(sec.findings), owner_values=dict(sec.values),
                     review_probes=probes, notes=tuple(notes))


def _package(ctx: _Ctx, kind: Literal["npm", "pypi"], spec: str, args: Sequence[str],
             env: Mapping[str, str], name: str | None, notes: list[str]) -> Inference:
    if kind == "npm":
        at = spec.rfind("@")
        ident, version = (spec[:at], spec[at + 1:]) if at > 0 else (spec, None)
        ok = bool(T.NPM_NAME.match(ident))
    else:
        pm = _PYPI_SPEC.match(spec)
        ident, version = (pm.group(1), pm.group(2)) if pm else (spec, None)
        ok = pm is not None and bool(T.PYPI_NAME.match(ident))
    if not ok:
        return _fail("rejected", kind, f"not a valid {kind} package name", name)
    # ADR 0100: a config file on the device becomes a file mounted under /config; its
    # content is given at install (pasted, uploaded or sent by the owner's AI)
    args, env, needs = rewrite_files(args, env)
    if needs:
        notes = [*notes, f"reads {len(needs)} file(s) from the computer: "
                 + ", ".join(n.local for n in needs) + "; give the content when installing"]
    inf = _package_inner(ctx, kind, ident, version, args, env, name, notes)
    return replace(inf, files=tuple(needs)) if needs and inf.outcome == "draft" else inf


def _package_inner(ctx: _Ctx, kind: Literal["npm", "pypi"], ident: str, version: str | None,
                   args: Sequence[str], env: Mapping[str, str], name: str | None,
                   notes: list[str]) -> Inference:
    if _local_arg(args):
        return _fail("device_capability", kind,
                     "uses local paths on this device; it stays in the client", name)
    if _loopback_arg(args):
        return _fail("device_capability", kind,
                     "connects to a program on this computer; it stays in the client", name)
    advice = SERVER_PLAIN
    if _curated(ctx, kind, ident) is None:  # a curated entry decides by its own placement
        local = _local_only(ctx, kind, ident)
        if local is not None:  # known local-only package (catalog/local-only)
            return Inference("device_capability", kind, name=name, catalog_id=local.id,
                             reason=f"{local.title} works with this computer; it stays in "
                                    "the client", placement=catalog_device(local.title))
        doc = _snapshot(ctx, kind, ident)
        descriptions = [*ctx.hints, *([str(doc.get("description") or "")] if doc else [])]
        advice = advise(ctx.catalog.signals, ident, args, descriptions)
        if advice.default == "device" and ctx.prefer == "auto":
            return _fail("device_capability", kind, "controls a browser, app or the desktop "
                         "of this computer; it stays in the client", name, placement=advice)
    lookup_probe = f"{kind} metadata for {ident} (mcpName, bin)"
    known = _from_known(ctx, kind, ident, name, env, {}, (lookup_probe,))
    if known is not None:
        return _placed(known, advice)
    b = DraftBuilder(id=_id(ctx, ident), title=ident,
                     description=f"{kind} package {ident}.")
    b.source = {"kind": kind, "identifier": ident}
    if version:
        b.source["version"] = version
    b.source["runtime_hint"] = "npx" if kind == "npm" else "uvx"
    # ADR 0096: a pasted package usually talks to its own API; it gets HTTPS to public
    # hosts (private ranges and the server's own services stay blocked by the egress
    # proxy). The owner narrows it to a host list on the MCP page.
    b.extra["network"] = {"egress": "public"}
    if not version:
        notes = [*notes, "no version given: the current one is looked up and pinned at "
                         "install"]
    sec = _Secrets(ctx)
    env_out, _ = _env_and_headers(b, sec, env, {})
    ep: dict[str, Any] = {}
    a = _args(b, sec, args)
    if a:
        ep["args"] = a
    if env_out:
        ep["env"] = env_out
    b.entrypoint = ep
    return _placed(_done(ctx, b, sec, kind, name, (lookup_probe,), notes), advice)


def _docker(ctx: _Ctx, argv: Sequence[str], env: Mapping[str, str],
            name: str | None) -> Inference:
    try:
        run = parse_docker_run(list(argv))
    except DockerOptionRejected as e:
        return _fail("rejected", "oci", str(e), name)
    image = run.image
    digest = None
    if "@" in image:
        image, digest = image.split("@", 1)
    tag = None
    if ":" in image.rsplit("/", 1)[-1]:
        image, tag = image.rsplit(":", 1)
    if not T.OCI_REPO.match(image):
        return _fail("rejected", "oci", "not a valid image name", name)
    known = _from_known(ctx, "oci", image, name, env, {}, ())
    if known is not None:
        return known
    b = DraftBuilder(id=_id(ctx, image), title=image,
                     description=f"Container image {image}.")
    b.source = {"kind": "oci", "image": image}
    if tag:
        b.source["version"] = tag
    if digest:
        b.source["digest"] = digest
    sec = _Secrets(ctx)
    # -e NAME (inherit) takes its value from the snippet's env, if any
    merged = {k: (v if v is not None else env.get(k, "")) for k, v in run.env.items()}
    merged.update({k: v for k, v in env.items() if k not in merged})
    env_out, _ = _env_and_headers(b, sec, {k: v for k, v in merged.items()}, {})
    ep: dict[str, Any] = {}
    a = _args(b, sec, run.args)
    if a:
        ep["args"] = a
    if env_out:
        ep["env"] = env_out
    b.entrypoint = ep
    if run.volumes:
        b.extra["volumes"] = [{"name": T.config_name(n), "path": p} for n, p, _ in run.volumes]
    return _done(ctx, b, sec, "oci", name, (f"resolve {image}:{tag or 'latest'} to a digest",))


def _git(ctx: _Ctx, url: str, name: str | None) -> Inference:
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    segs = [s for s in p.path.split("/") if s]
    if len(segs) < 2:
        return _fail("unsupported", "git", "a repository URL needs <owner>/<repo>", name)
    repo = segs[1].removesuffix(".git")
    clean = urlunsplit(("https", host, f"/{segs[0]}/{repo}", "", ""))
    probes = (f"look for server.json, selfmcp.connector.yaml, package.json, pyproject.toml "
              f"in {clean}",)
    known = _from_known(ctx, "git", clean, name, {}, {}, probes)
    if known is not None:
        return known
    b = DraftBuilder(id=_id(ctx, repo), title=repo,
                     description=f"Repository on {host}.")
    b.source = {"kind": "git", "url": clean}
    notes = ["branch or path in the URL ignored; review pins a commit"] if len(segs) > 2 else []
    return _done(ctx, b, _Secrets(ctx), "git", name, probes, notes)


def _remote(ctx: _Ctx, url: str, headers: Mapping[str, str], name: str | None,
            transport: str | None = None) -> Inference:
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname:
        return _fail("unsupported", "remote", "remote connectors need an https:// URL", name)
    host = p.hostname.lower()
    if host in GIT_HOSTS or p.path.endswith(".git"):
        return _git(ctx, url, name)
    sec = _Secrets(ctx)
    clean, removed = split_url(url)
    clean = urlunsplit(urlsplit(clean)._replace(fragment=""))  # never sent to the server
    bare = urlunsplit((p.scheme, host + (f":{p.port}" if p.port else ""),
                       urlsplit(clean).path, "", ""))  # no credentials, even in probe text
    probes = (f"server/discover and initialize at {bare}", "401 + protected resource metadata",
              "/.well-known server.json")
    known = _from_known(ctx, "remote", bare, name, {}, headers, probes)
    if known is not None:
        return known
    labels = [lbl for lbl in host.split(".")[:-1] if lbl not in ("mcp", "www", "api", "server")]
    # the client config entry name wins over a host label (ADR 0096)
    b = DraftBuilder(id=_id(ctx, name if name and T.slug(name) else
                            (labels[0] if labels else host)), title=name or host,
                     description=f"Remote MCP server at {host}.")
    for slot_raw, value in removed.items():
        slot = b.add_secret(slot_raw, inject="arg")
        clean = clean.replace(f"{{secret.{slot_raw}}}", f"{{secret.{slot}}}")
        sec.add(slot, "credential in URL", value)
    _, hdrs = _env_and_headers(b, sec, {}, headers)
    b.source = {"kind": "remote", "url": clean}
    if hdrs:
        b.source["headers"] = hdrs
    b.transport = transport or ("sse" if p.path.rstrip("/").endswith("/sse")
                                else "streamable-http")
    b.extra["network"] = {"egress": "public"}
    notes = ["legacy SSE transport"] if b.transport == "sse" else []
    return _done(ctx, b, sec, "remote", name, probes, notes)


def _registry(ctx: _Ctx, rname: str, name: str | None) -> Inference:
    for m in ctx.catalog.curated:
        if m.registry_name == rname:
            if m.placement == "device":
                return Inference("device_capability", "registry", name=name, catalog_id=m.id,
                                 reason="runs on the device next to the client (local-only)",
                                 placement=catalog_device(m.title))
            return Inference("draft", "registry", name=name, manifest=m, catalog_id=m.id,
                             confidence={"source": "known"})
    for doc in ctx.catalog.snapshot:
        if doc.get("name") == rname:
            imp = from_server_json(doc, existing_ids=ctx.existing)
            if imp.manifest is None:
                return _fail("unsupported" if imp.status == "unsupported" else "rejected",
                             "registry", imp.reason or "not importable", name)
            return _imported(imp, "registry", name, ("community, unreviewed registry entry",))
    return _fail("unsupported", "registry",
                 f"{rname} is not in the cached registry snapshot; the review screen can "
                 "fetch it from the official registry", name,
                 review_probes=(f"official registry entry {rname}",))


# ---- command lines and config entries

def _claude_mcp_add(ctx: _Ctx, rest: list[str], env: Mapping[str, str]) -> Inference:
    """``claude mcp add [-t http|sse|stdio] [-H "K: V"]... [-e K=V]... [-s scope] name
    (url | -- command args...)`` (ADR 0096): the same as its config entry."""
    env, headers = dict(env), {}
    transport, pos, cmd = "stdio", [], None
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            cmd = rest[i + 1:]
            break
        flag, eq, val = a.partition("=")
        if flag in ("-t", "--transport", "-H", "--header", "-e", "--env", "-s", "--scope"):
            if not eq:
                i += 1
                if i >= len(rest):
                    return _fail("rejected", "unknown", f"{flag} needs a value")
                val = rest[i]
            if flag in ("-t", "--transport"):
                transport = val
            elif flag in ("-H", "--header"):
                k, _, v = val.partition(":")
                headers[k.strip()] = v.strip()
            elif flag in ("-e", "--env"):
                k, _, v = val.partition("=")
                env[k] = v
        elif a.startswith("-"):
            return _fail("unsupported", "unknown", f"claude mcp add option {_opt(a)} is "
                         "not supported")
        else:
            pos.append(a)
        i += 1
    name = pos[0] if pos else None
    if cmd is None and len(pos) >= 2 and pos[1].lower().startswith(("https://", "http://")):
        return _entry_inner(ctx, name, {"url": pos[1], "headers": headers,
                                        "type": transport})
    if cmd is None and len(pos) >= 2:
        cmd = pos[1:]
    if not cmd:
        return _fail("unsupported", "unknown", "claude mcp add without a URL or command",
                     name)
    return _command(ctx, list(cmd), env, name)


def _command(ctx: _Ctx, argv: list[str], env: Mapping[str, str],
             name: str | None) -> Inference:
    env = dict(env)
    while argv and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
        k, _, v = argv.pop(0).partition("=")
        env[k] = v
    if not argv:
        return _fail("unsupported", "unknown", "no command", name)
    cmd, rest = argv[0], argv[1:]
    if cmd.lower() in ("claude", "claude.exe") and rest[:2] == ["mcp", "add"]:
        return _claude_mcp_add(ctx, rest[2:], env)
    if len(argv) == 1 and cmd.startswith("@"):
        return _bare(ctx, cmd, name)
    if re.match(r"^[A-Za-z]:", cmd):  # a Windows drive path (shlex ate the backslashes)
        return _fail("device_capability", "unknown",
                     "runs a local program; it stays on this device", name)
    base = re.split(r"[\\/]", cmd)[-1].lower()
    if base in SHELLS:
        return _fail("rejected", "unknown", f"{base}: shell commands are never runnable on "
                     "the server", name)
    if ("/" in cmd or "\\" in cmd) and base not in ("npx", "uvx", "docker", "pnpm", "bunx",
                                                    "pipx"):
        return _fail("device_capability", "unknown",
                     "runs a local program; it stays on this device", name)
    if base in ("npx", "npx.cmd"):
        notes: list[str] = []
        while rest and rest[0].startswith("-"):
            if rest[0] in ("-y", "--yes"):
                rest = rest[1:]
                continue
            return _fail("unsupported", "npm",
                         f"npx option {_opt(rest[0])} is not supported", name)
        if not rest:
            return _fail("unsupported", "npm", "npx without a package", name)
        return _package(ctx, "npm", rest[0], rest[1:], env, name, notes)
    if base in ("uvx", "uvx.exe"):
        if rest and rest[0].startswith("-"):
            return _fail("unsupported", "pypi",
                         f"uvx option {_opt(rest[0])} is not supported", name)
        if not rest:
            return _fail("unsupported", "pypi", "uvx without a package", name)
        return _package(ctx, "pypi", rest[0], rest[1:], env, name, [])
    if base in ("python", "python3", "python.exe", "py") and len(rest) >= 2 and rest[0] == "-m":
        return _package(ctx, "pypi", rest[1], rest[2:], env, name,
                        ["module name taken as the PyPI name"])
    if base in ("docker", "docker.exe"):
        if not rest or rest[0] != "run":
            return _fail("unsupported", "oci", "only `docker run <image>` is supported", name)
        return _docker(ctx, rest[1:], env, name)
    m4 = _m4_launcher(base, rest)
    if m4 is not None:
        launcher, kind, rest = m4
        if rest and rest[0].startswith("-"):
            return _fail("unsupported", kind,
                         f"{launcher} option {_opt(rest[0])} is not supported", name)
        if not rest:
            return _fail("unsupported", kind, f"{launcher} without a package", name)
        return _package(ctx, kind, rest[0], rest[1:], env, name,
                        [f"launched with `{launcher}`; installed from {kind} like "
                         f"`{'npx' if kind == 'npm' else 'uvx'}`"])
    if base in LATER and (not LATER[base] or (rest and rest[0] == LATER[base])):
        return _fail("unsupported", "unknown",
                     f"{base} {LATER[base]} is not a supported launcher", name)
    if base in INTERPRETERS:
        if _local_arg(rest) or any(a.endswith((".js", ".py", ".ts", ".mjs")) for a in rest):
            return _fail("device_capability", "unknown",
                         "runs a local program; it stays on this device", name)
        return _fail("unsupported", "unknown", f"{_cmd(base)}: not a supported launcher", name)
    if len(argv) == 1:
        return _bare(ctx, cmd, name)
    return _fail("unsupported", "unknown", f"{_cmd(base)}: not a supported launcher", name)


def _m4_launcher(base: str, rest: list[str]
                 ) -> tuple[str, Literal["npm", "pypi"], list[str]] | None:
    """``pnpm dlx``, ``bunx``, ``pipx run`` (ARCH §4.14, ADR 0050 #12): launcher name, the
    registry it installs from and the words after it."""
    base = base.removesuffix(".cmd").removesuffix(".exe")
    for launcher, kind in M4_LAUNCHERS.items():
        head, _, sub = launcher.partition(" ")
        if base != head:
            continue
        if not sub:
            return launcher, kind, rest
        if rest and rest[0] == sub:
            return launcher, kind, rest[1:]
    return None


def _cmd(base: str) -> str:
    return base if re.fullmatch(r"[a-z0-9._-]{1,40}", base) else "this command"


def _opt(a: str) -> str:
    """An option name for a reason; its value (``--registry=<url>``) is never echoed."""
    n = a.partition("=")[0]
    return repr(n) if re.fullmatch(r"--?[A-Za-z][A-Za-z0-9-]{0,40}", n) else "<option>"


def _bare(ctx: _Ctx, word: str, name: str | None) -> Inference:
    """A bare package name: scoped npm names are npm; otherwise only catalog matches."""
    if secret_value_reason(word) is not None:
        return _fail("rejected", "unknown", "this looks like a secret, not a connector; "
                     "nothing was kept", name)
    if word.startswith("@"):
        ident = word.rsplit("@", 1)[0] if word.count("@") > 1 else word
        if T.NPM_NAME.match(ident):
            return _package(ctx, "npm", word, [], {}, name, [])
    for m in ctx.catalog.curated:  # a curated catalog id ("time"): the reviewed entry
        si = _source_ident(m)
        if m.id == word and si and si[0] in ("npm", "pypi"):
            known = _from_known(ctx, si[0], si[1], name, {}, {}, ())  # type: ignore[arg-type]
            if known is not None:
                return known
    for kind in ("npm", "pypi"):
        known = _from_known(ctx, kind, word, name, {}, {}, ())  # type: ignore[arg-type]
        if known is not None:
            return known
    if not (T.NPM_NAME.match(word) or T.PYPI_NAME.match(word)):
        return _fail("unsupported", "unknown", "not a package name, URL or command", name)
    return _fail("unsupported", "unknown",
                 f"{word!r} is ambiguous: paste `npx {word}` or `uvx {word}`", name)


def _entry(ctx: _Ctx, name: str | None, e: Mapping[str, Any]) -> Inference:
    """One client-config entry (Claude/Cursor JSON or Codex TOML table)."""
    desc = e.get("description")
    ctx.hints = (str(desc)[:2000],) if isinstance(desc, str) and desc.strip() else ()
    try:
        return _placed(_entry_inner(ctx, name, e), SERVER_PLAIN)
    finally:
        ctx.hints = ()


def _entry_inner(ctx: _Ctx, name: str | None, e: Mapping[str, Any]) -> Inference:
    env = {str(k): str(v) for k, v in (e.get("env") or e.get("environment") or {}).items()}
    headers = {str(k): str(v) for k, v in (e.get("headers") or e.get("http_headers")
                                            or {}).items()}
    if e.get("bearer_token_env_var"):
        headers.setdefault("Authorization", "Bearer ")
    url = e.get("url") or e.get("serverUrl")
    if url and _loopback(_url_host(str(url))):
        # a server on this computer (e.g. a desktop app's own MCP endpoint, ADR 0083)
        return _fail("device_capability", "remote",
                     "a server running on this computer; it stays in the client", name)
    if url:
        t = str(e.get("type") or e.get("transport") or "")
        transport = "sse" if t == "sse" else None
        r = _remote(ctx, str(url), {k: v for k, v in headers.items() if v.strip()}, name,
                    transport)
        if e.get("bearer_token_env_var") and r.manifest is not None:
            b_notes = (*r.notes, "token comes from an environment variable on the device; "
                       "the owner types it on review")
            r = replace(r, notes=b_notes)
        return r
    cmd = e.get("command")
    if isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd):
        # OpenCode: "command": ["npx", "-y", "pkg"] (ADR 0096)
        return _command(ctx, [*cmd, *[str(a) for a in (e.get("args") or [])]], env, name)
    if not isinstance(cmd, str) or not cmd:
        return _fail("unsupported", "unknown", "entry has neither command nor url", name)
    args = [str(a) for a in (e.get("args") or [])]
    try:
        argv = shlex.split(cmd) if " " in cmd and not args else [cmd]
    except ValueError:
        return _fail("rejected", "unknown", "command line could not be parsed", name)
    return _command(ctx, [*argv, *args], env, name)


def _entries(data: Any) -> list[tuple[str | None, Mapping[str, Any]]] | None:
    if not isinstance(data, Mapping):
        return None
    for key in ("mcpServers", "servers", "mcp_servers", "context_servers", "mcp"):
        sub = data.get(key)
        if isinstance(sub, Mapping):
            return [(str(k), v) for k, v in sub.items() if isinstance(v, Mapping)]
    if "command" in data or "url" in data or "serverUrl" in data:
        return [(None, data)]
    if all(isinstance(v, Mapping) and ("command" in v or "url" in v) for v in data.values()) \
            and data:
        return [(str(k), v) for k, v in data.items()]
    return None


def _structured(ctx: _Ctx, text: str) -> InferResult | None:
    data: Any = None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return InferResult(ctx.channel, (_fail("rejected", "unknown", "not valid JSON"),))
    elif text.startswith("[") or re.search(r"(?m)^\s*\[mcp_servers\.", text):
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return InferResult(ctx.channel, (_fail("rejected", "unknown", "not valid TOML"),))
    else:
        return None
    if isinstance(data, Mapping) and isinstance(data.get("name"), str) and (
            "packages" in data or "remotes" in data):  # a server.json document
        imp = from_server_json(data, existing_ids=ctx.existing)
        if imp.manifest is None:
            return InferResult(ctx.channel, (_fail(
                "unsupported" if imp.status == "unsupported" else "rejected", "registry",
                imp.reason or "not importable"),))
        return InferResult(ctx.channel, (_imported(imp, "registry", None),))
    entries = _entries(data)
    if not entries:
        return InferResult(ctx.channel, (_fail("unsupported", "unknown",
                                               "no MCP server entry found"),))
    items = []
    for nm, e in entries:
        inf = _entry(ctx, nm, e)
        if inf.manifest is not None:
            ctx.existing.add(inf.manifest.id)
        items.append(inf)
    return InferResult(ctx.channel, tuple(items))


def _connection_string(text: str) -> bool:
    """URL-style, libpq keyword or ADO.NET/ODBC connection string, also behind one
    ``ENV_NAME=`` prefix (``DATABASE_URL=postgres://...``)."""
    for t in (text, _ENV_PREFIX.sub("", text, count=1).strip("'\"")):
        if _DSN_URL.match(t) or (_KW_DSN.search(t) and "=" in t.split()[0]):
            return True
        if ";" in t and _SEMI_DSN_HOST.search(t) and _SEMI_DSN_AUTH.search(t):
            return True
    return False


def infer(text: str, channel: InputChannel, *, catalog: InferCatalog = EMPTY_CATALOG,
          origin: str | None = None, existing_ids: Collection[str] = (),
          placement: PlacementPref = "auto", keep_values: bool = False) -> InferResult:
    """Classify pasted text offline. ``keep_values`` (ADR 0096, model channel only when the
    owner's permissions let their AI install): secrets are kept for the vault, not dropped.
    ``channel`` decides what happens to detected secrets: ``model`` drops them, ``owner``
    returns them in ``owner_values`` (``origin`` labels where they came
    from, e.g. "config file <path>").

    ``placement="server"`` is the owner's "move to the server" (ADR 0085): signals that
    would keep a package on the computer are ignored and a draft is built; what cannot run
    on a server at all (local paths, own scripts, loopback, catalog local-only entries)
    stays a device capability."""
    if channel not in ("model", "owner"):
        raise ValueError("channel must be model or owner")
    if placement not in ("auto", "server"):
        raise ValueError("placement must be auto or server")
    r = _infer(text, channel, catalog, origin, existing_ids, placement, keep_values)
    return InferResult(r.channel, tuple(_placed(i, SERVER_PLAIN) for i in r.items))


def _infer(text: str, channel: InputChannel, catalog: InferCatalog, origin: str | None,
           existing_ids: Collection[str], placement: PlacementPref,
           keep_values: bool = False) -> InferResult:
    ctx = _Ctx(channel, catalog, origin, existing_ids, placement, keep_values)
    text = (text or "").strip()
    if not text:
        return InferResult(channel, (_fail("unsupported", "unknown", "nothing pasted"),))
    if len(text) > MAX_INPUT:
        return InferResult(channel, (_fail("rejected", "unknown", "input too large"),))
    s = _structured(ctx, text)
    if s is not None:
        return s
    if "\n" in text:
        return InferResult(channel, (_fail("unsupported", "unknown",
                                           "paste one URL, command or config snippet"),))
    low = text.lower()
    if _connection_string(text):
        return InferResult(channel, (_fail(
            "unsupported", "connection_string", "a database or service address (connection "
            "string), not a connector; nothing was kept"),))
    if low.startswith(("https://", "http://")):
        return InferResult(channel, (_remote(ctx, text, {}, None),))
    m = re.match(r"^git@([a-z0-9.-]+):([\w.-]+)/([\w.-]+?)(?:\.git)?$", text)
    if m:
        return InferResult(channel, (_git(ctx, f"https://{m.group(1)}/{m.group(2)}/"
                                               f"{m.group(3)}", None),))
    if _REGISTRY_NAME.match(text) and not text.startswith("@"):
        return InferResult(channel, (_registry(ctx, text, None),))
    try:
        argv = shlex.split(text)
    except ValueError:
        return InferResult(channel, (_fail("rejected", "unknown",
                                           "command line could not be parsed"),))
    return InferResult(channel, (_command(ctx, argv, {}, None),))

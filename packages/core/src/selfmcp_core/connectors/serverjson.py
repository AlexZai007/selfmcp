"""MCP Registry ``server.json`` <-> manifest: import and export (ARCH §4.3, F17, ADR 0037).

Mapping, in short: one package (first of oci > pypi > npm) or else the first remote becomes
``source``; the rest is kept in ``provenance.alternates``. ``environmentVariables`` and
header/argument inputs become config properties or secret slots (``isSecret`` or a
secret-looking value). Secret values never enter the draft: not in config defaults, URLs,
docker runtime arguments or the ``provenance`` copies (``_scrub``).

SelfMCP-only fields come back from the publisher-provided ``_meta`` key and never carry
trust. ``effects`` and ``tool_hints`` go into the draft, where ``hints.gate`` already treats
them as proposals below ``curated``. The fields that widen what the container may do (``run``,
``volumes``, ``network``, ``events``, ``auth``, ``provides``, ``placement``) stay out of the
draft: they are returned in ``ServerJsonImport.meta_proposals`` and applied only when the
owner accepts them (``apply_meta_proposals``). Every input field is accounted for in
``ServerJsonImport.consumed`` (the lossless check in the tests).

Export (``to_server_json``) is the reverse mapping. It writes templates back as inputs and
``variables``, SelfMCP-only fields under the publisher-provided ``_meta`` key, and never a
literal that looks like a secret. Every export is imported back before it is returned:
``ServerJsonExport.lost`` names the manifest fields that did not survive.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from selfmcp_core.connectors import _text as T
from selfmcp_core.connectors.dockeropts import DockerOptionRejected, parse_docker_run
from selfmcp_core.connectors.draft import DraftBuilder
from selfmcp_core.connectors.manifest import (
    TRUST_KEYS,
    AuthAlternative,
    Manifest,
    ManifestInvalid,
    Run,
    Volume,
    parse_manifest,
)
from selfmcp_core.connectors.secretscan import secret_name, secret_value_reason, split_url

PUBLISHER_PROVIDED = "io.modelcontextprotocol.registry/publisher-provided"
SELFMCP_META_KEY = re.compile(r"^io\.github\.[A-Za-z0-9-]+\.selfmcp/connector$")
META_FIELDS = ("effects", "tool_hints", "run", "volumes", "network", "events", "auth",
               "provides", "placement")
META_APPLIED = ("effects", "tool_hints")  # gated by trust in ``hints.gate``
META_PROPOSED = ("run", "volumes", "network", "events", "auth", "provides", "placement")
SUPPORTED_REGISTRIES = ("oci", "pypi", "npm")  # preference order
UNSUPPORTED_REGISTRIES = ("nuget", "cargo", "mcpb")
REMOVED = "<removed>"
_SECRET_MARK = "\x00secret\x00"  # noqa: S105 - a marker, not a password; stands in for a secret value inside docker arguments
# An argument with none of these keys takes no value: it is a bare flag.
_VALUE_KEYS = frozenset({"value", "default", "valueHint", "choices", "isSecret", "variables",
                         "isRequired", "format", "placeholder"})

Status = Literal["ok", "unsupported", "rejected"]


@dataclass(frozen=True)
class ServerJsonImport:
    status: Status
    manifest: Manifest | None
    reason: str | None = None
    consumed: frozenset[str] = frozenset()  # JSON pointers of input fields used or kept
    # ``_meta`` fields kept out of the draft until the owner accepts them (scrubbed values)
    meta_proposals: Mapping[str, Any] = field(default_factory=dict)
    meta_applied: tuple[str, ...] = ()  # ``_meta`` fields in the draft (trust-gated hints)
    notes: tuple[str, ...] = ()


class _Reject(Exception):
    def __init__(self, status: Status, reason: str) -> None:
        super().__init__(reason)
        self.status = status


def leaf_pointers(doc: Any, base: str = "") -> Iterator[str]:
    """JSON pointers of every leaf (scalars and empty containers)."""
    if isinstance(doc, Mapping) and doc:
        for k, v in doc.items():
            yield from leaf_pointers(v, f"{base}/{str(k).replace('~', '~0').replace('/', '~1')}")
    elif isinstance(doc, list) and doc:
        for i, v in enumerate(doc):
            yield from leaf_pointers(v, f"{base}/{i}")
    else:
        yield base


def covered(pointer: str, consumed: Collection[str]) -> bool:
    return any(pointer == c or pointer.startswith(c + "/") for c in consumed)


def _scrub(obj: Any) -> Any:
    """A copy safe to keep in the draft: ``value``/``default`` of inputs that are secret
    (``isSecret``, a secret-looking name) are dropped; URLs lose their credentials; any
    other secret-looking string becomes ``<removed>``."""
    if isinstance(obj, Mapping):
        name = obj.get("name")
        secretish = obj.get("isSecret") is True or (
            isinstance(name, str) and secret_name(name))
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k in ("value", "default") and secretish:
                continue
            out[str(k)] = _scrub(v)
        return out
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    if isinstance(obj, str):
        if re.match(r"^[a-z][a-z0-9+.-]*://", obj, re.I) and " " not in obj:
            clean, found = split_url(obj)
            if found:
                return re.sub(r"\{secret\.[a-z0-9_]+\}", REMOVED, clean)
            return clean
        if secret_value_reason(obj) is not None:
            return REMOVED
    return obj


_PORT_REF = re.compile(r"^[a-z][a-z0-9+.-]*://[^/?#]*?(:\{(?:config\.)?[A-Za-z_][A-Za-z0-9_-]*\})"
                       r"(?=[/?#]|$)", re.I)


def _split_templated_url(url: str) -> tuple[str, dict[str, str]]:
    """``split_url`` for a URL whose port may be a ``{config.x}`` template or a ``{name}``
    reference (a package that listens on a configurable port). Such a port is not a number,
    so it is set aside while the URL is parsed; without this the whole URL would count as
    one unparseable secret.
    The fragment is dropped: it is never sent to the server."""
    port = _PORT_REF.match(url)
    if port:
        url = url[:port.start(1)] + url[port.end(1):]
    clean, removed = split_url(url)
    parts = urlsplit(clean)._replace(fragment="")
    if port:
        parts = parts._replace(netloc=parts.netloc + port.group(1))
    return urlunsplit(parts), removed


class _Importer:
    def __init__(self, doc: Mapping[str, Any], existing_ids: Collection[str]) -> None:
        self.doc = doc
        self.existing = set(existing_ids)
        self.used: set[str] = set()
        self.notes: list[str] = []
        self.proposals: dict[str, Any] = {}
        self.remote = False  # a remote has no process, so no argument is in a process list

    def use(self, ptr: str) -> None:
        self.used.add(ptr)

    # ---- inputs -> config / secrets
    def _input(self, b: DraftBuilder, ptr: str, name: str, inp: Mapping[str, Any], *,
               slot_inject: str, env: str | None = None,
               header: str | None = None) -> str | None:
        """One ``Input`` -> a config property or a secret slot; returns the template ref
        (``{config.x}``/``{secret.x}``), or ``None`` for a fixed non-secret value."""
        for k in ("description", "isRequired", "isSecret", "default", "format", "choices",
                  "value", "placeholder", "variables", "isRepeated", "valueHint", "name",
                  "type"):
            if k in inp:
                self.use(f"{ptr}/{k}")
        value = inp.get("value")
        variables = inp.get("variables") or {}
        desc = inp.get("description")
        required = bool(inp.get("isRequired", False))
        if value is not None and variables:
            return self._template(b, ptr, str(value), variables)
        value_secret = value is not None and secret_value_reason(str(value)) is not None
        default_secret = inp.get("default") is not None and \
            secret_value_reason(str(inp["default"])) is not None
        # A secret-looking name counts only when no fixed value is given (authors often
        # forget isSecret on API_KEY-style variables).
        name_secret = value is None and secret_name(env or header or name)
        if value is not None and not inp.get("isSecret") and not value_secret:
            return None  # fixed value, rendered literally by the caller
        if value is not None:
            self.notes.append(f"{ptr}: a secret value was dropped; the owner types it on review")
        if inp.get("isSecret") or value is not None or default_secret or name_secret:
            slot = b.add_secret(name, label=(desc or name), inject=slot_inject, env=env,
                                header=header, required=required, description=desc,
                                in_process_list=slot_inject == "arg" and not self.remote,
                                confidence="known" if inp.get("isSecret") else "inferred")
            return f"{{secret.{slot}}}"
        prop: dict[str, Any] = {"type": {"number": "number", "boolean": "boolean"}.get(
            str(inp.get("format", "string")), "string"), "title": name[:80]}
        if desc:
            prop["description"] = desc
        if inp.get("choices"):
            prop["enum"] = list(inp["choices"])
        if inp.get("default") is not None:
            prop["default"] = _coerce(inp["default"], prop["type"])
        if inp.get("placeholder"):
            prop["x-placeholder"] = str(inp["placeholder"])
        cname = b.add_config(name, prop, required=required, confidence="known")
        return f"{{config.{cname}}}"

    def _template(self, b: DraftBuilder, ptr: str, value: str,
                  variables: Mapping[str, Any]) -> str:
        out = value
        for vname, vinp in variables.items():
            vptr = f"{ptr}/variables/{vname}"
            self.use(vptr)
            ref = self._input(b, vptr, vname, vinp if isinstance(vinp, Mapping) else {},
                              slot_inject="arg")
            out = out.replace("{" + vname + "}", ref or str(vinp.get("value", "")))
        return out

    def _args(self, b: DraftBuilder, ptr: str, args: list[Any]) -> list[str]:
        out: list[str] = []
        for i, a in enumerate(args):
            aptr = f"{ptr}/{i}"
            if not isinstance(a, Mapping):
                raise _Reject("rejected", f"{aptr}: argument must be an object")
            kind = a.get("type", "positional")
            label = str(a.get("valueHint") or a.get("name") or f"arg{i}").lstrip("-")
            if kind == "named" and not (set(a) & _VALUE_KEYS):
                for k in a:  # a bare flag such as ``--rm`` or ``--yes``
                    self.use(f"{aptr}/{k}")
                flag = str(a.get("name", ""))
                if not flag:
                    raise _Reject("rejected", f"{aptr}: named argument without a name")
                out.append(flag)
                continue
            ref = self._input(b, aptr, label, a, slot_inject="arg")
            val = ref if ref is not None else (str(a["value"]) if "value" in a else None)
            if kind == "named":
                flag = str(a.get("name", ""))
                if not flag:
                    raise _Reject("rejected", f"{aptr}: named argument without a name")
                out += [flag] if val is None else [flag, val]
            elif val is not None:
                out.append(val)
            if a.get("isRepeated"):
                self.notes.append(f"{aptr}: repeated argument imported once")
        return out

    def _docker_args(self, ptr: str, args: list[Any]) -> list[str]:
        """``docker run`` runtime arguments become manifest structure (env, volumes), not
        templates: variables resolve to their fixed value or default, else their name.
        Secret inputs (``isSecret`` or a secret-looking value) resolve to a marker that turns
        the env key into a secret slot; their values are never used."""
        out: list[str] = []
        for i, a in enumerate(args):
            aptr = f"{ptr}/{i}"
            if not isinstance(a, Mapping):
                raise _Reject("rejected", f"{aptr}: argument must be an object")
            for k in a:
                self.use(f"{aptr}/{k}")
            val = a.get("value", a.get("default"))
            if isinstance(val, str):
                for vname, vinp in (a.get("variables") or {}).items():
                    if isinstance(vinp, Mapping):
                        raw = vinp.get("value", vinp.get("default"))
                        secret = vinp.get("isSecret") is True or (
                            raw is not None and secret_value_reason(str(raw)) is not None)
                        sub = _SECRET_MARK if secret else (vname if raw is None else raw)
                    else:
                        sub = vname
                    val = val.replace("{" + str(vname) + "}", str(sub))
            if val is not None and a.get("isSecret") is True:
                k, eq, _ = str(val).partition("=")
                val = f"{k}={_SECRET_MARK}" if eq and T.ENV_NAME.match(k) else _SECRET_MARK
            if a.get("type", "positional") == "named":
                out.append(str(a.get("name", "")))
            if val is not None:
                out.append(str(val))
        return out

    def _env(self, b: DraftBuilder, ptr: str, envs: list[Any]) -> dict[str, str]:
        env: dict[str, str] = {}
        for i, e in enumerate(envs):
            eptr = f"{ptr}/{i}"
            if not isinstance(e, Mapping) or not T.ENV_NAME.match(str(e.get("name", ""))):
                raise _Reject("rejected", f"{eptr}: bad environment variable")
            name = str(e["name"])
            ref = self._input(b, eptr, name, e, slot_inject="env", env=name)
            if ref is not None and ref.startswith("{secret.") and not e.get("variables"):
                continue  # the env slot injects itself
            env[name] = ref if ref is not None else str(e["value"])
        return env

    def _headers(self, b: DraftBuilder, ptr: str, headers: list[Any]) -> dict[str, str]:
        out: dict[str, str] = {}
        for i, h in enumerate(headers):
            hptr = f"{ptr}/{i}"
            if not isinstance(h, Mapping) or not T.HEADER_NAME.match(str(h.get("name", ""))):
                raise _Reject("rejected", f"{hptr}: bad header")
            name = str(h["name"])
            ref = self._input(b, hptr, name, h, slot_inject="header", header=name)
            if ref is not None and ref.startswith("{secret.") and not h.get("variables"):
                continue  # the header slot injects itself
            out[name] = ref if ref is not None else str(h["value"])
        return out

    # ---- sources
    def _package(self, b: DraftBuilder, ptr: str, pkg: Mapping[str, Any]) -> None:
        rt = pkg["registryType"]
        for k in ("registryType", "identifier", "version", "registryBaseUrl", "runtimeHint",
                  "fileSha256"):
            if k in pkg:
                self.use(f"{ptr}/{k}")
        ident = str(pkg.get("identifier", ""))
        version = pkg.get("version")
        src: dict[str, Any]
        if rt == "oci":
            image, tag, digest = _split_image(ident)
            src = {"kind": "oci", "image": image}
            if tag or version:
                src["version"] = tag or str(version)
            if digest:
                src["digest"] = digest
        else:
            src = {"kind": rt, "identifier": ident}
            if version:
                src["version"] = str(version)
            if pkg.get("runtimeHint"):
                src["runtime_hint"] = str(pkg["runtimeHint"])
            if pkg.get("fileSha256"):
                src["file_sha256"] = str(pkg["fileSha256"])
        if pkg.get("registryBaseUrl"):
            if split_url(str(pkg["registryBaseUrl"]))[1]:
                raise _Reject("rejected", f"{ptr}/registryBaseUrl carries credentials")
            src["registry_base_url"] = str(pkg["registryBaseUrl"])
        b.source = src
        b.version = str(version or b.version)
        transport = pkg.get("transport") or {"type": "stdio"}
        self.use(f"{ptr}/transport/type")
        b.transport = str(transport.get("type", "stdio"))
        ep: dict[str, Any] = {}
        if transport.get("url"):
            self.use(f"{ptr}/transport/url")
            ep["url"] = str(transport["url"])  # {name} refs resolved after the arguments
        if "headers" in transport:
            self.use(f"{ptr}/transport/headers")
            hdrs = self._headers(b, f"{ptr}/transport/headers", list(transport["headers"]))
            if hdrs:
                ep["headers"] = hdrs
        env = self._env(b, f"{ptr}/environmentVariables",
                        list(pkg.get("environmentVariables") or []))
        if "environmentVariables" in pkg and not pkg["environmentVariables"]:
            self.use(f"{ptr}/environmentVariables")
        if rt == "oci":
            rargs = self._docker_args(f"{ptr}/runtimeArguments",
                                      list(pkg.get("runtimeArguments") or []))
        else:
            rargs = self._args(b, f"{ptr}/runtimeArguments",
                               list(pkg.get("runtimeArguments") or []))
        if "runtimeArguments" in pkg and not pkg["runtimeArguments"]:
            self.use(f"{ptr}/runtimeArguments")
        pargs = self._args(b, f"{ptr}/packageArguments", list(pkg.get("packageArguments") or []))
        if "packageArguments" in pkg and not pkg["packageArguments"]:
            self.use(f"{ptr}/packageArguments")
        if rt == "oci" and rargs:
            if any(_SECRET_MARK in a and not re.match(r"^(--env=)?[A-Za-z_][A-Za-z0-9_]*=", a)
                   for a in rargs):
                raise _Reject("rejected", "a secret docker runtime argument that is not an "
                              "environment variable")
            try:
                run = parse_docker_run([*rargs, "image"])
            except DockerOptionRejected as e:
                raise _Reject("rejected", f"docker option not allowed: {e}") from None
            slots = {sl["env"] for sl in b.secrets if sl.get("env")}
            for k, v in run.env.items():
                if k in env or k in slots:
                    continue
                if v is not None and _SECRET_MARK in v:
                    self.notes.append(f"docker -e {k}: a secret input; the owner types it on "
                                      "review")
                    b.add_secret(k, label=k, inject="env", env=k)
                elif v is not None and secret_value_reason(v) is None and not secret_name(k):
                    cname = b.add_config(k, {"type": "string", "title": k, "default": v})
                    env[k] = f"{{config.{cname}}}"
                elif v is not None or secret_name(k):
                    if v is not None:
                        self.notes.append(f"docker -e {k}: a secret value was dropped")
                    b.add_secret(k, label=k, inject="env", env=k)
                else:
                    cname = b.add_config(k, {"type": "string", "title": k})
                    env[k] = f"{{config.{cname}}}"
            vols = b.extra.setdefault("volumes", [])
            for vname, path, _ro in run.volumes:
                vols.append({"name": T.config_name(vname), "path": path})
            rargs = []
        if "url" in ep:
            ep["url"] = self._url_secrets(b, f"{ptr}/transport/url",
                                          self._resolve_refs(b, ep["url"]))
            if re.search(r"\{[A-Za-z_][A-Za-z0-9_-]*\}", ep["url"]):
                self.notes.append(f"{ptr}/transport/url refers to a name that no argument or "
                                  "environment variable defines; it is kept as written")
        if rargs:
            ep["runtime_args"] = rargs
        if pargs:
            ep["args"] = pargs
        if env:
            ep["env"] = env
        b.entrypoint = ep

    @staticmethod
    def _resolve_refs(b: DraftBuilder, text: str) -> str:
        """``{name}`` in a package transport URL refers to an argument's ``valueHint``."""
        def sub(m: re.Match[str]) -> str:
            name = T.config_name(m.group(1))
            if name in b.properties:
                return f"{{config.{name}}}"
            return m.group(0)
        return re.sub(r"\{([A-Za-z_][A-Za-z0-9_-]*)\}", sub, text)

    def _url_secrets(self, b: DraftBuilder, ptr: str, url: str) -> str:
        """Credentials in a URL (userinfo, secret query values or path segments) become
        secret slots; their values are dropped (the owner types them on review)."""
        clean, removed = _split_templated_url(url)
        for raw in removed:
            slot = b.add_secret(raw, inject="arg")
            clean = clean.replace(f"{{secret.{raw}}}", f"{{secret.{slot}}}")
        if removed:
            self.notes.append(f"{ptr}: a credential was removed from the URL; the owner "
                              "types it on review")
        return clean

    def _remote(self, b: DraftBuilder, ptr: str, rem: Mapping[str, Any]) -> None:
        self.use(f"{ptr}/type")
        self.use(f"{ptr}/url")
        self.remote = True
        url = str(rem.get("url", ""))
        if rem.get("variables"):
            url = self._template(b, ptr, url, rem["variables"])
        b.transport = str(rem.get("type", "streamable-http"))
        url = self._url_secrets(b, f"{ptr}/url", url)
        src: dict[str, Any] = {"kind": "remote", "url": url}
        hdrs = self._headers(b, f"{ptr}/headers", list(rem.get("headers") or []))
        if "headers" in rem and not rem["headers"]:
            self.use(f"{ptr}/headers")
        if hdrs:
            src["headers"] = hdrs
        b.source = src
        b.extra["network"] = {"egress": "public"}

    def _meta(self, b: DraftBuilder) -> tuple[str, ...]:
        meta = self.doc.get("_meta")
        if not isinstance(meta, Mapping):
            return ()
        self.use("/_meta")
        keep = {k: v for k, v in meta.items() if k != PUBLISHER_PROVIDED}
        pub = meta.get(PUBLISHER_PROVIDED)
        taken: tuple[str, ...] = ()
        if isinstance(pub, Mapping):
            other = {}
            for key, val in pub.items():
                if SELFMCP_META_KEY.match(str(key)) and isinstance(val, Mapping):
                    claims = [k for k in val if str(k).lower() in TRUST_KEYS]
                    if claims:
                        raise _Reject("rejected",
                                      f"_meta claims trust ({', '.join(claims)}); trust is "
                                      "derived from the source")
                    unknown = sorted(set(val) - set(META_FIELDS))
                    if unknown:
                        raise _Reject("rejected", f"_meta has unknown connector keys {unknown}")
                    for f in META_APPLIED:
                        if f in val:
                            b.extra[f] = _scrub(val[f])
                    taken = tuple(f for f in META_APPLIED if f in val)
                    self.proposals = {f: _scrub(val[f]) for f in META_PROPOSED if f in val}
                else:
                    other[key] = val
            if other:
                keep[PUBLISHER_PROVIDED] = other
        if keep:
            b.extra.setdefault("provenance", {})["meta"] = _scrub(keep)
        return taken

    def run(self) -> ServerJsonImport:
        d = self.doc
        for k in ("name", "description", "version", "title", "$schema", "websiteUrl"):
            if k in d:
                self.use(f"/{k}")
        name = str(d.get("name", ""))
        if "/" not in name:
            raise _Reject("rejected", "name must be <namespace>/<name>")
        cid = T.slug(name.split("/", 1)[1])
        base, n = cid, 2
        while cid in self.existing:
            cid, n = f"{base[:37]}-{n}", n + 1
        b = DraftBuilder(id=cid, title=str(d.get("title") or name.split("/", 1)[1]),
                         description=str(d.get("description") or name),
                         version=str(d.get("version") or "0.0.0"))
        prov: dict[str, Any] = {}
        if isinstance(d.get("repository"), Mapping):
            self.use("/repository")
            prov["repository"] = {k: _scrub(str(v)) for k, v in d["repository"].items()}
        if d.get("websiteUrl"):
            prov["website_url"] = _scrub(str(d["websiteUrl"]))
        if isinstance(d.get("icons"), list):
            self.use("/icons")
            prov["icons"] = _scrub(list(d["icons"]))
        if d.get("$schema"):
            prov["schema_url"] = _scrub(str(d["$schema"]))
        pkgs = [p for p in (d.get("packages") or []) if isinstance(p, Mapping)]
        rems = [r for r in (d.get("remotes") or []) if isinstance(r, Mapping)]
        if "packages" in d and not d["packages"]:
            self.use("/packages")
        if "remotes" in d and not d["remotes"]:
            self.use("/remotes")
        chosen: tuple[str, int] | None = None
        for rt in SUPPORTED_REGISTRIES:
            idx = next((i for i, p in enumerate(pkgs) if p.get("registryType") == rt), None)
            if idx is not None:
                chosen = ("packages", idx)
                break
        if chosen is None and rems:
            chosen = ("remotes", 0)
        if chosen is None:
            kinds = sorted({str(p.get("registryType")) for p in pkgs})
            for i in range(len(pkgs)):
                self.use(f"/packages/{i}")
            what = ", ".join(kinds) or "nothing to install"
            raise _Reject("unsupported", f"unsupported source in alpha: {what}")
        alternates: list[dict[str, Any]] = []
        for i, p in enumerate(pkgs):
            if chosen != ("packages", i):
                self.use(f"/packages/{i}")
                alternates.append({"package": _scrub(p)})
        for i, r in enumerate(rems):
            if chosen != ("remotes", i):
                self.use(f"/remotes/{i}")
                alternates.append({"remote": _scrub(r)})
        if chosen[0] == "packages":
            self._package(b, f"/packages/{chosen[1]}", pkgs[chosen[1]])
        else:
            self._remote(b, f"/remotes/{chosen[1]}", rems[chosen[1]])
        if alternates:
            prov["alternates"] = alternates
        b.extra["registry_name"] = name
        if prov:
            b.extra.setdefault("provenance", {}).update(prov)
        taken = self._meta(b)
        manifest = b.build()
        # Checked on top of the ones already kept (``run`` first), because some fields are
        # valid only together: events need the service run mode.
        proposals: dict[str, Any] = {}
        accepted = manifest
        for f, v in self.proposals.items():
            try:
                accepted = apply_meta_proposals(accepted, {f: v}, [f])
            except ManifestInvalid as e:
                self.notes.append(f"_meta {f} ignored: {e}")
                continue
            proposals[f] = v
        return ServerJsonImport("ok", manifest, consumed=frozenset(self.used),
                                meta_proposals=proposals, meta_applied=taken,
                                notes=tuple(self.notes))


def apply_meta_proposals(manifest: Manifest, proposals: Mapping[str, Any],
                         accepted: Collection[str]) -> Manifest:
    """The draft with the ``_meta`` fields the owner accepted on review. Raises
    ``ManifestInvalid`` if the result is not a valid manifest."""
    data = dict(manifest.to_json())
    for f in accepted:
        if f not in META_PROPOSED or f not in proposals:
            raise ManifestInvalid([f"{f!r} is not a pending _meta proposal"])
        data[f] = proposals[f]
    return parse_manifest(data)


def _coerce(v: Any, typ: str) -> Any:
    if typ == "number":
        try:
            return float(v) if "." in str(v) else int(v)
        except ValueError:
            return v
    if typ == "boolean" and isinstance(v, str):
        return v.lower() in ("true", "1", "yes")
    return v


def _split_image(ident: str) -> tuple[str, str | None, str | None]:
    """``[registry/]repo[:tag][@sha256:...]`` -> (image, tag, digest)."""
    digest = None
    if "@" in ident:
        ident, digest = ident.split("@", 1)
    tag = None
    last = ident.rsplit("/", 1)[-1]
    if ":" in last:
        ident, tag = ident.rsplit(":", 1)
    return ident, tag, digest


def from_server_json(doc: Mapping[str, Any], *,
                     existing_ids: Collection[str] = ()) -> ServerJsonImport:
    """Import one ``server.json``. Never raises for bad input: the status says why."""
    if not isinstance(doc, Mapping):
        return ServerJsonImport("rejected", None, "server.json must be an object")
    imp = _Importer(doc, existing_ids)
    try:
        return imp.run()
    except _Reject as e:
        return ServerJsonImport(e.status, None, str(e), consumed=frozenset(imp.used),
                                notes=tuple(imp.notes))
    except ManifestInvalid as e:
        return ServerJsonImport("rejected", None, f"imported manifest is invalid: {e}",
                                consumed=frozenset(imp.used), notes=tuple(imp.notes))


# ------------------------------------------------------------------ export (M2b WS-Export)

DEFAULT_SCHEMA_URL = "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"
REGISTRY_NAME = re.compile(r"^[A-Za-z0-9.-]+/[A-Za-z0-9._-]+$")
REGISTRY_DESCRIPTION_MAX = 100  # the official registry refuses longer descriptions
_ORG = re.compile(r"^[A-Za-z0-9-]+$")
_GITHUB_NAMESPACE = re.compile(r"^io\.github\.([A-Za-z0-9-]+)/")
_WHOLE_REF = re.compile(r"^\{(config|secret)\.([a-zA-Z_][a-zA-Z0-9_]*)\}$")
_SAFE_LABEL = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_LAST = 1 << 30
_PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_.-]*\}")  # {config.x}, {secret.x}, {name}
_NEUTRAL = "{config.x}"  # what the URL scanner accepts in place of any placeholder
_URLISH = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_PIECES = re.compile(r"[:=,;&@/?]+")
_PAIR = re.compile(r"^-{0,2}([A-Za-z_][A-Za-z0-9_.-]*)=(.+)$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# Fixed values that cannot be a credential, whatever the name says (``USE_AUTH=true``).
_HARMLESS = frozenset({"", "true", "false", "yes", "no", "on", "off", "0", "1", "none", "null"})
_MOVE = "move it into a secret slot (or a config property without a default) before exporting"


def _secret_key(name: str) -> bool:
    """An env, header, flag or variable name that says its value is a credential."""
    return secret_name(name.lstrip("-").replace("-", "_"))


def _fixed(value: Any) -> bool:
    """A literal with no placeholder that could be a credential."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return False
    text = str(value)
    return text.strip().lower() not in _HARMLESS and not _PLACEHOLDER.search(text)


def _url_leak(url: str) -> bool:
    try:
        fragment = urlsplit(url).fragment
    except ValueError:
        return True
    return bool(_split_templated_url(url)[1]) or secret_value_reason(fragment) is not None


def _suspect(text: str, *, pairs: bool = False) -> bool:
    """A literal that is, or holds, something that looks like a secret. Placeholders are
    not literals. A text without placeholders is judged whole, as the import judges it;
    then every word, and every piece of a word (``pw:<token>``), because the value scanner
    matches whole values only. ``pairs``: also ``NAME=value`` words with a secret-sounding
    name."""
    words = _PLACEHOLDER.sub(_NEUTRAL, text).split()
    if not _PLACEHOLDER.search(text) and secret_value_reason(text) is not None:
        return True
    for word in words:
        if _URLISH.match(word):
            if _url_leak(word):
                return True
            continue
        pair = _PAIR.match(word) if pairs else None
        if pair and _secret_key(pair.group(1)) and _fixed(pair.group(2)):
            return True
        for piece in [word, *_PIECES.split(word)]:
            piece = piece.replace(_NEUTRAL, "")
            if piece and secret_value_reason(piece) is not None:
                return True
    return False


def _leak(obj: Any, ptr: str = "", name: str | None = None) -> str | None:
    """JSON pointer of the first place in a document that holds what looks like a secret:
    a suspect string, a URL with a credential, or a fixed ``value``/``default`` of an input
    that is secret by flag or by name. The mark an import leaves where it dropped a secret
    (``<removed>``) is not one."""
    if isinstance(obj, str):
        return ptr if _suspect(obj.replace(REMOVED, _NEUTRAL)) else None
    if isinstance(obj, Mapping):
        if isinstance(obj.get("name"), str):
            name = obj["name"]
        secretish = obj.get("isSecret") is True or (name is not None and _secret_key(name))
        for k, v in obj.items():
            here = f"{ptr}/{str(k).replace('~', '~0').replace('/', '~1')}"
            if isinstance(v, str):
                v = v.replace(REMOVED, _NEUTRAL)
            if k in ("value", "default") and secretish and _fixed(v):
                return here
            if k == "fileSha256" and isinstance(v, str) and _SHA256.match(v):
                continue
            if k == "identifier" and isinstance(v, str):  # may end in @sha256:<digest>
                if secret_value_reason(v) is not None:
                    return here
                continue
            if k == "variables" and isinstance(v, Mapping):
                found = next((f for vk, vv in v.items()
                              if (f := _leak(vv, f"{here}/{vk}", str(vk))) is not None), None)
            elif isinstance(v, str):
                found = here if _suspect(v, pairs=k in ("value", "default")) else None
            else:
                found = _leak(v, here)
            if found is not None:
                return found
        return None
    if isinstance(obj, list):
        return next((f for i, v in enumerate(obj)
                     if (f := _leak(v, f"{ptr}/{i}")) is not None), None)
    return None


@dataclass(frozen=True)
class ServerJsonExport:
    status: Status
    document: Mapping[str, Any] | None
    reason: str | None = None
    # manifest fields (dotted paths) that differ after importing the document back
    lost: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def lossless(self) -> bool:
        return self.status == "ok" and not self.lost


def _default_text(v: Any) -> str | None:
    """A config default as the string ``server.json`` wants (``_coerce`` reads it back)."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float | str):
        return str(v)
    return None


class _Exporter:
    def __init__(self, manifest: Manifest, namespace: str | None, org: str | None) -> None:
        self.m = manifest
        self.namespace = namespace
        self.org = org
        cfg = manifest.config
        self.props: dict[str, Mapping[str, Any]] = dict(cfg.get("properties", {}))
        self.prop_index = {n: i for i, n in enumerate(self.props)}
        self.required = set(cfg.get("required", []))
        self.slots = {s.name: s for s in manifest.secrets}
        self.slot_index = {s.name: i for i, s in enumerate(manifest.secrets)}
        self.warnings: list[str] = []

    # ---- inputs
    def _literal(self, where: str, text: str) -> None:
        """Refuse a literal that looks like a secret. The reason names the place only."""
        if _suspect(text, pairs=True):
            raise _Reject("rejected", f"{where}: a literal value looks like a secret; {_MOVE}")

    def _named(self, where: str, name: str, text: str) -> None:
        """Refuse a fixed value under a secret-sounding env, header or flag name: a password
        a person chose looks like any other word, so the name is the only sign."""
        if _secret_key(name) and _fixed(text):
            raise _Reject("rejected", f"{where}: a fixed value under a secret-sounding name; "
                          + _MOVE)

    def _url(self, where: str, url: str) -> None:
        if _split_templated_url(url)[1]:
            raise _Reject("rejected", f"{where}: the URL carries a credential; move it into "
                          "a secret slot before exporting")

    def _cfg_label(self, name: str) -> str:
        title = self.props[name].get("title")
        if isinstance(title, str) and _SAFE_LABEL.match(title) and T.config_name(title) == name:
            return title
        return name

    def _cfg_attrs(self, name: str) -> dict[str, Any]:
        p = self.props[name]
        out: dict[str, Any] = {}
        if p.get("description"):
            out["description"] = str(p["description"])
        if name in self.required:
            out["isRequired"] = True
        if p.get("type") in ("number", "integer"):
            out["format"] = "number"
        elif p.get("type") == "boolean":
            out["format"] = "boolean"
        if p.get("enum"):
            out["choices"] = [str(c) for c in p["enum"]]
            for c in out["choices"]:
                self._literal(f"config.{name}.enum", c)
        default = _default_text(p.get("default"))
        if default is not None:
            self._literal(f"config.{name}.default", default)
            out["default"] = default
        if p.get("x-placeholder"):
            self._literal(f"config.{name}.x-placeholder", str(p["x-placeholder"]))
            out["placeholder"] = str(p["x-placeholder"])
        return out

    def _slot_label(self, name: str) -> str:
        label = self.slots[name].label
        return label if _SAFE_LABEL.match(label) and T.config_name(label) == name else name

    def _slot_attrs(self, name: str, natural: str) -> dict[str, Any]:
        """``natural``: the label the import gives a slot that has no description."""
        slot = self.slots[name]
        out: dict[str, Any] = {}
        desc = slot.description or (slot.label if slot.label != natural else None)
        if desc:
            out["description"] = desc
        if slot.required:
            out["isRequired"] = True
        out["isSecret"] = True
        return out

    def _refs(self, text: str) -> list[tuple[str, str]]:
        return [(k, n) for k, n in T.template_refs(text)
                if (k == "config" and n in self.props) or (k == "secret" and n in self.slots)]

    def _slot_rank(self, text: str) -> int:
        """Position of the first secret slot a template uses (keeps the slot order)."""
        return min((self.slot_index[n] for k, n in self._refs(text) if k == "secret"),
                   default=_LAST)

    def _templated(self, text: str) -> tuple[str, dict[str, Any]]:
        """``a{config.x}b`` -> (``a{x}b``, ``variables``)."""
        labels: dict[tuple[str, str], str] = {}
        for kind, name in self._refs(text):
            labels[(kind, name)] = (self._cfg_label(name) if kind == "config"
                                    else self._slot_label(name))

        def sub(mt: re.Match[str]) -> str:
            label = labels.get((mt.group(1), mt.group(2)))
            return mt.group(0) if label is None else "{" + label + "}"

        order = sorted(labels, key=lambda kn: (kn[0] == "secret", self.prop_index[kn[1]]
                                               if kn[0] == "config" else self.slot_index[kn[1]]))
        variables = {labels[kn]: (self._cfg_attrs(kn[1]) if kn[0] == "config"
                                  else self._slot_attrs(kn[1], labels[kn])) for kn in order}
        return T.TEMPLATE_REF.sub(sub, text), variables

    def _value(self, where: str, text: str) -> dict[str, Any]:
        """One argument value: a whole reference is an input, a mix is ``variables``."""
        whole = _WHOLE_REF.match(text)
        if whole and (whole.group(1), whole.group(2)) in self._refs(text):
            kind, name = whole.group(1), whole.group(2)
            if kind == "config":
                return {"valueHint": self._cfg_label(name), **self._cfg_attrs(name)}
            label = self._slot_label(name)
            return {"valueHint": label, **self._slot_attrs(name, label)}
        self._literal(where, text)
        if self._refs(text):
            value, variables = self._templated(text)
            return {"value": value, "variables": variables}
        return {"value": text}

    def _args(self, where: str, tokens: list[str]) -> list[dict[str, Any]]:
        """A flat argv back into arguments. A flag takes the next token as its value unless
        that token is a flag too; the flattened list is the same either way."""
        def is_flag(tok: str) -> bool:
            return tok.startswith("-") and not T.template_refs(tok)

        out: list[dict[str, Any]] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if is_flag(tok):
                self._literal(f"{where}[{i}]", tok)
                if i + 1 < len(tokens) and not is_flag(tokens[i + 1]):
                    self._named(f"{where}[{i + 1}]", tok, tokens[i + 1])
                    out.append({"type": "named", "name": tok,
                                **self._value(f"{where}[{i + 1}]", tokens[i + 1])})
                    i += 2
                    continue
                out.append({"type": "named", "name": tok})
            else:
                out.append({"type": "positional", **self._value(f"{where}[{i}]", tok)})
            i += 1
        return out

    def _key_values(self, where: str, templates: Mapping[str, str], inject: str,
                    ) -> list[dict[str, Any]]:
        """Environment variables or headers: the templates, then the slots injected there."""
        plain: list[dict[str, Any]] = []
        ranked: list[tuple[int, dict[str, Any]]] = []
        for key, text in templates.items():
            whole = _WHOLE_REF.match(text)
            entry: dict[str, Any]
            if (whole and whole.group(1) == "config" and whole.group(2) in self.props
                    and T.config_name(key) == whole.group(2)):
                entry = {"name": key, **self._cfg_attrs(whole.group(2))}
            elif self._refs(text):
                self._literal(f"{where}.{key}", text)
                value, variables = self._templated(text)
                entry = {"name": key, "value": value, "variables": variables}
            else:
                self._named(f"{where}.{key}", key, text)
                self._literal(f"{where}.{key}", text)
                entry = {"name": key, "value": text}
            rank = self._slot_rank(text)
            if rank == _LAST:
                plain.append(entry)
            else:
                ranked.append((rank, entry))
        for slot in self.m.secrets:
            if slot.inject != inject:
                continue
            key = str(slot.env if inject == "env" else slot.header)
            if T.config_name(key) == slot.name and not slot.prefix:
                entry = {"name": key, **self._slot_attrs(slot.name, key)}
            else:  # keep the slot name: other fields (auth.token_slot) refer to it
                self._literal(f"secrets.{slot.name}.prefix", slot.prefix or "")
                entry = {"name": key, "value": f"{slot.prefix or ''}{{{slot.name}}}",
                         "variables": {slot.name: self._slot_attrs(slot.name, slot.name)}}
            ranked.append((self.slot_index[slot.name], entry))
        return plain + [e for _, e in sorted(ranked, key=lambda re_: re_[0])]

    # ---- sources
    def _package(self) -> dict[str, Any]:
        m, src, ep = self.m, self.m.source, self.m.entrypoint
        pkg: dict[str, Any] = {"registryType": src.kind}
        if src.kind == "oci":
            pkg["identifier"] = (src.image + (f":{src.version}" if src.version else "")  # type: ignore[union-attr]
                                 + (f"@{src.digest}" if src.digest else ""))  # type: ignore[union-attr]
        else:
            pkg["identifier"] = src.identifier  # type: ignore[union-attr]
            for key, attr in (("version", "version"), ("runtimeHint", "runtime_hint"),
                              ("fileSha256", "file_sha256")):
                if getattr(src, attr) is not None:
                    pkg[key] = getattr(src, attr)
        base = getattr(src, "registry_base_url", None)
        if base is not None:
            self._url("source.registry_base_url", base)
            pkg["registryBaseUrl"] = base
        transport: dict[str, Any] = {"type": m.transport}
        if ep.url is not None:
            if any(k == "secret" for k, _ in T.template_refs(ep.url)):
                raise _Reject("unsupported", "entrypoint.url uses a secret slot; a package "
                              "transport URL in server.json has no place for one")
            self._url("entrypoint.url", ep.url)
            homes = [*ep.args, *ep.env.values(), *ep.headers.values(),
                     *(() if src.kind == "oci" else ep.runtime_args)]
            known = {n for text in homes for k, n in T.template_refs(text) if k == "config"}
            orphans = sorted({n for k, n in T.template_refs(ep.url) if k == "config"} - known)
            if orphans:
                raise _Reject("unsupported", "entrypoint.url uses config "
                              f"{', '.join(orphans)}, which no argument, environment variable "
                              "or header carries: server.json cannot declare it for a package "
                              "transport URL")
            transport["url"] = re.sub(r"\{config\.([a-zA-Z_][a-zA-Z0-9_]*)\}", r"{\1}", ep.url)
        headers = self._key_values("entrypoint.headers", ep.headers, "header")
        if headers:
            transport["headers"] = headers
        pkg["transport"] = transport
        env = self._key_values("entrypoint.env", ep.env, "env")
        if env:
            pkg["environmentVariables"] = env
        if src.kind == "oci":
            # ``docker run`` options: only named volumes have a home; env is listed above
            rargs = [{"type": "named", "name": "-v", "value": f"{v.name}:{v.path}"}
                     for v in m.volumes]
        else:
            rargs = self._args("entrypoint.runtime_args", list(ep.runtime_args))
        if rargs:
            pkg["runtimeArguments"] = rargs
        pargs = self._args("entrypoint.args", list(ep.args))
        if pargs:
            pkg["packageArguments"] = pargs
        return pkg

    def _remote(self) -> dict[str, Any]:
        src = self.m.source
        assert src.kind == "remote"
        self._url("source.url", src.url)
        url, variables = self._templated(src.url)
        rem: dict[str, Any] = {"type": self.m.transport, "url": url}
        if variables:
            rem["variables"] = variables
        headers = self._key_values("source.headers", src.headers, "header")
        if headers:
            rem["headers"] = headers
        return rem

    def _meta_fields(self) -> dict[str, Any]:
        """SelfMCP-only fields that differ from what an import without ``_meta`` gives."""
        m = self.m
        dumped = m.to_json()
        defaults: dict[str, Any] = {"events": [], "provides": [], "placement": "server",
                                    "auth": [AuthAlternative(kind="none")]}
        default_network = {"egress": "public"} if m.source.kind == "remote" else {}
        out: dict[str, Any] = {}
        if any((m.effects.read, m.effects.write, m.effects.send)):
            out["effects"] = dumped["effects"]
        if m.tool_hints:
            out["tool_hints"] = {
                tool: h.model_dump(mode="json", exclude_defaults=True)
                for tool, h in m.tool_hints.items()}
        if m.run != Run():
            out["run"] = dumped["run"]
        from_docker = m.source.kind == "oci" and all(
            v == Volume(name=v.name, path=v.path) for v in m.volumes)
        if m.volumes and not from_docker:
            out["volumes"] = dumped["volumes"]
        if m.network.model_dump(exclude_defaults=True) != default_network:
            out["network"] = dumped["network"]
        for f, default in defaults.items():
            if getattr(m, f) != default:
                out[f] = dumped[f]
        return out

    def run(self) -> dict[str, Any]:
        m = self.m
        if m.source.kind in ("git", "local"):
            raise _Reject("unsupported", f"a {m.source.kind} source has no server.json package "
                          "type: publish the connector to npm, PyPI or an OCI registry (or "
                          "host it as a remote) and export that manifest")
        name = m.registry_name
        if name is None:
            if not self.namespace:
                raise _Reject("rejected", "the manifest has no registry_name: pass a "
                              "namespace such as io.github.<owner>")
            name = f"{self.namespace}/{m.id}"
        if not REGISTRY_NAME.match(name) or not 3 <= len(name) <= 200:
            raise _Reject("rejected", "the registry name must look like <namespace>/<name> "
                          "(letters, digits, dots and dashes)")
        prov = m.provenance
        doc: dict[str, Any] = {
            "$schema": (prov.schema_url if prov and prov.schema_url else DEFAULT_SCHEMA_URL),
            "name": name, "title": m.title, "description": m.description,
            "version": m.version}
        if len(m.description) > REGISTRY_DESCRIPTION_MAX:
            self.warnings.append(f"description is longer than {REGISTRY_DESCRIPTION_MAX} "
                                 "characters: the official registry refuses it")
        alternates: list[Mapping[str, Any]] = []
        meta: dict[str, Any] = {}
        if prov is not None:
            if prov.website_url:
                doc["websiteUrl"] = prov.website_url
            if prov.repository:
                doc["repository"] = dict(prov.repository)
            if prov.icons:
                doc["icons"] = list(prov.icons)
            alternates = list(prov.alternates)
            meta = dict(prov.meta)
        packages = [dict(a["package"]) for a in alternates if isinstance(a.get("package"), Mapping)]
        remotes = [dict(a["remote"]) for a in alternates if isinstance(a.get("remote"), Mapping)]
        if any(REMOVED in str(a) for a in alternates):
            self.warnings.append("alternate packages or remotes had secret values removed on "
                                 f"import ({REMOVED!r} is in their place): edit them before "
                                 "publishing")
        if m.source.kind == "remote":
            remotes.insert(0, self._remote())
        else:
            packages.insert(0, self._package())
        if packages:
            doc["packages"] = packages
        if remotes:
            doc["remotes"] = remotes
        fields = self._meta_fields()
        publisher = {k: v for k, v in dict(meta.get(PUBLISHER_PROVIDED) or {}).items()
                     if not SELFMCP_META_KEY.match(str(k))}
        if fields:
            github = _GITHUB_NAMESPACE.match(name)
            org = self.org or (github.group(1) if github else None)
            if org is None or not _ORG.match(org):
                raise _Reject("rejected", "SelfMCP-only fields go under the _meta key "
                              "io.github.<org>.selfmcp/connector: pass the org (letters, "
                              "digits, dashes)")
            publisher[f"io.github.{org}.selfmcp/connector"] = fields
        # The registry accepts publisher extensions under one key only (ARCH F17); the other
        # ``_meta`` keys are its own (status, publish dates) and are not ours to write.
        owned = sorted(str(k) for k in meta if k != PUBLISHER_PROVIDED)
        if owned:
            self.warnings.append(f"{len(owned)} registry-owned _meta key(s) are not exported: "
                                 "only the publisher-provided key may be published")
        if publisher:
            doc["_meta"] = {PUBLISHER_PROVIDED: publisher}
        # One pass over the finished document: what came from ``provenance`` (alternates,
        # other publishers' ``_meta``, repository, website, icons, schema URL) and the
        # SelfMCP ``_meta`` fields were written by hand, by a catalog or by a scaffold, and
        # nothing above has looked at them.
        leak = _leak(doc)
        if leak is not None:
            raise _Reject("rejected", f"server.json {leak}: looks like it holds a secret or a "
                          "URL credential; fix the manifest field it comes from before "
                          "exporting")
        return doc


def _comparable(data: Mapping[str, Any], like: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Manifest JSON with order-free parts normalised. With ``like`` (the exported manifest),
    the two fields an export may add (registry name, schema URL) are dropped if it had none.
    Registry-owned ``_meta`` keys are never exported, so they are not compared."""
    out = {k: v for k, v in data.items() if k != "provenance"}
    cfg = dict(out.get("config") or {})
    cfg["required"] = sorted(cfg.get("required") or [])
    out["config"] = cfg
    out["secrets"] = {s["name"]: s for s in out.get("secrets") or []}
    prov = dict(data.get("provenance") or {})
    prov["meta"] = {k: v for k, v in dict(prov.get("meta") or {}).items()
                    if k == PUBLISHER_PROVIDED}
    prov = {k: v for k, v in prov.items() if v not in ([], {})}
    if like is not None:
        if "registry_name" not in like:
            out.pop("registry_name", None)
        if "schema_url" not in dict(like.get("provenance") or {}):
            prov.pop("schema_url", None)
    if prov:
        out["provenance"] = prov
    return out


def _diff(a: Any, b: Any, path: str = "", depth: int = 0) -> Iterator[str]:
    if isinstance(a, Mapping) and isinstance(b, Mapping) and depth < 3:
        for k in sorted(set(a) | set(b)):
            yield from _diff(a.get(k), b.get(k), f"{path}.{k}" if path else str(k), depth + 1)
    elif a != b:
        yield path


def round_trip_loss(manifest: Manifest, doc: Mapping[str, Any]) -> tuple[str, ...]:
    """Import ``doc`` back (every ``_meta`` proposal accepted) and name what differs from
    ``manifest``. Raises ``ManifestInvalid`` if the document does not import."""
    back = from_server_json(doc)
    if back.status != "ok" or back.manifest is None:
        raise ManifestInvalid([f"the export does not import back: {back.reason}"])
    again = apply_meta_proposals(back.manifest, back.meta_proposals, list(back.meta_proposals))
    mine = manifest.to_json()
    return tuple(_diff(_comparable(mine), _comparable(again.to_json(), mine)))


def to_server_json(manifest: Manifest, *, namespace: str | None = None,
                   org: str | None = None) -> ServerJsonExport:
    """Export a manifest as an MCP Registry ``server.json``. Never raises for a manifest it
    cannot export: the status says why. ``namespace`` names a manifest without a
    ``registry_name`` (``<namespace>/<id>``); ``org`` is for the ``_meta`` key when the name
    is not under ``io.github.<org>``."""
    exp = _Exporter(manifest, namespace, org)
    try:
        doc = exp.run()
        lost = round_trip_loss(manifest, doc)
    except _Reject as e:
        return ServerJsonExport(e.status, None, str(e), warnings=tuple(exp.warnings))
    except ManifestInvalid as e:
        return ServerJsonExport("rejected", None, "; ".join(e.errors),
                                warnings=tuple(exp.warnings))
    return ServerJsonExport("ok", doc, lost=lost, warnings=tuple(exp.warnings))

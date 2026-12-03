"""MCP Registry ``server.json`` -> manifest **import** (ARCH §4.3, F17). Export is M4+.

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
from selfmcp_core.connectors.manifest import TRUST_KEYS, Manifest, ManifestInvalid, parse_manifest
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


class _Importer:
    def __init__(self, doc: Mapping[str, Any], existing_ids: Collection[str]) -> None:
        self.doc = doc
        self.existing = set(existing_ids)
        self.used: set[str] = set()
        self.notes: list[str] = []
        self.proposals: dict[str, Any] = {}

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
                                in_process_list=slot_inject == "arg",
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
        clean, removed = split_url(url)
        clean = urlunsplit(urlsplit(clean)._replace(fragment=""))  # never sent to the server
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
        proposals: dict[str, Any] = {}
        for f, v in self.proposals.items():
            try:
                apply_meta_proposals(manifest, {f: v}, [f])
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

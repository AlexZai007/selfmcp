"""What the MCP screens read out of a connector manifest (ADR 0096): where it comes from,
links to its pages, how it runs. Everything returned is data for ``v()``; links are
https only and carry no credentials."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

_BAD = re.compile(r"[\s\"'<>`\\]")


def safe_https(url: object) -> str | None:
    """An https URL without credentials, templates or odd characters, or None."""
    if not isinstance(url, str) or len(url) > 300 or _BAD.search(url) or "{" in url:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        return None
    return url


def _map(x: object) -> Mapping[str, Any]:
    return x if isinstance(x, Mapping) else {}


def source_of(mj: Mapping[str, Any]) -> dict[str, str]:
    """kind, what (package, image, URL or repository) and the pinned version."""
    src = _map(mj.get("source"))
    kind = str(src.get("kind") or "unknown")
    what = src.get("identifier") or src.get("image") or src.get("url") or src.get("path")
    version = src.get("version") or src.get("commit") or src.get("digest") \
        or mj.get("version") or ""
    return {"kind": kind, "what": str(what or ""), "version": str(version)[:80]}


def registry_page(kind: str, ident: str) -> str | None:
    if not ident:
        return None
    if kind == "npm":
        return "https://www.npmjs.com/package/" + quote(ident, safe="@/")
    if kind == "pypi":
        return "https://pypi.org/project/" + quote(ident, safe="") + "/"
    return None


def links_of(mj: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(kind, url) with kind one of repository / registry / homepage, https only."""
    src = source_of(mj)
    prov = _map(mj.get("provenance"))
    out: list[tuple[str, str]] = []
    repo = safe_https(_map(prov.get("repository")).get("url"))
    if repo is None and src["kind"] == "git":
        repo = safe_https(src["what"])
    if repo:
        out.append(("repository", repo))
    reg = registry_page(src["kind"], src["what"])
    if reg:
        out.append(("registry", reg))
    home = safe_https(prov.get("website_url")) or safe_https(
        _map(mj.get("publisher")).get("url"))
    if home and home not in (repo, reg):
        out.append(("homepage", home))
    return out


def runs_of(mj: Mapping[str, Any]) -> dict[str, Any]:
    run = _map(mj.get("run"))
    limits = _map(run.get("limits"))
    net = _map(mj.get("network"))
    raw = net.get("hosts")
    hosts: list[Any] = raw if isinstance(raw, list) else []
    return {"mode": str(run.get("mode") or "on_demand"),
            "memory_mb": limits.get("memory_mb"),
            "egress": str(net.get("egress") or "none"),
            "hosts": [str(h) for h in hosts][:30]}


def env_of(mj: Mapping[str, Any]) -> dict[str, str]:
    """slot name -> environment variable, for slots injected as env."""
    raw = mj.get("secrets")
    secrets: list[Any] = raw if isinstance(raw, list) else []
    return {str(s.get("name")): str(s.get("env")) for s in secrets
            if isinstance(s, Mapping) and s.get("name") and s.get("env")}


def slots_of(mj: Mapping[str, Any]) -> list[str]:
    raw = mj.get("secrets")
    secrets: list[Any] = raw if isinstance(raw, list) else []
    return [str(s.get("name")) for s in secrets if isinstance(s, Mapping) and s.get("name")]


_VERBS = {"get", "list", "create", "update", "delete", "remove", "add", "set", "change",
          "search", "find", "read", "write", "send", "fetch", "show", "describe", "enable",
          "disable", "attach", "detach", "assign", "unassign", "start", "stop", "restart",
          "reset", "power", "on", "off", "edit", "move", "copy", "rename", "check", "run",
          "convert", "upload", "download", "mark", "request", "rebuild", "resize", "apply",
          "rotate", "retry", "test", "by", "all", "my", "me", "info", "details", "a", "the",
          "to", "from", "for", "of"}


def tool_topics(names: list[str], ns: str = "", *, limit: int = 6) -> list[str]:
    """What a set of tools is about, from their names (ADR 0098): ``hz_list_servers``,
    ``hz_create_server`` -> ``servers``. Most frequent topics first."""
    count: dict[str, int] = {}
    for raw in names:
        name = raw[len(ns) + 1:] if ns and raw.startswith(ns + "_") else raw
        words = [w for w in re.split(r"[_\-.\s]+|(?<=[a-z])(?=[A-Z])", name) if w]
        rest = [w.lower() for w in words if w.lower() not in _VERBS]
        if not rest:
            continue
        topic = rest[-1]
        if topic.endswith("ies") and len(topic) > 4:
            topic = topic[:-3] + "y"
        elif topic.endswith("s") and not topic.endswith(("ss", "us")) and len(topic) > 2:
            topic = topic[:-1]
        count[topic] = count.get(topic, 0) + 1
    ranked = sorted(count, key=lambda k: (-count[k], k))
    return ranked[:limit]


def describe(mj: Mapping[str, Any], tool_names: list[str], ns: str = "") -> dict[str, Any]:
    """The line under an MCP's name: its own description when it has a real one, else the
    topics of its tools (ADR 0098). ``text`` is data for ``v()``; ``topics`` a list."""
    from selfmcp_core.connectors.infer import generic_description

    text = " ".join(str(mj.get("description") or "").split())
    if not generic_description(text):
        return {"text": text, "topics": []}
    return {"text": "", "topics": tool_topics(tool_names, ns)}


def short_digest(digest: str | None) -> str:
    """``sha256:0123…`` shortened to 12 hex digits; anything else (a package pin that
    repeats the source) is not shown."""
    d = str(digest or "")
    if d.startswith("sha256:") and len(d) > 19:
        return d[:19]
    return ""

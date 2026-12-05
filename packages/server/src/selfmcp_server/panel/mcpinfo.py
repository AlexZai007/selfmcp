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

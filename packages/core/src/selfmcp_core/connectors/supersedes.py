"""``supersedes`` matching (ARCH §4.14 (5), ADR 0020 #1).

A manifest lists the third-party packages it replaces for the same account. Matching is
pure data: no service names live in code.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from selfmcp_core.connectors.manifest import Manifest

SupersedeKind = str  # npm | pypi | oci | remote | git


def normalize(kind: str, value: str) -> str:
    v = value.strip()
    if kind == "npm":
        return v.lower()
    if kind == "pypi":
        return re.sub(r"[-_.]+", "-", v).lower()  # PEP 503
    if kind == "oci":
        v = v.split("@", 1)[0]
        last = v.rsplit("/", 1)[-1]
        if ":" in last:
            v = v.rsplit(":", 1)[0]
        v = v.lower().removeprefix("docker.io/").removeprefix("index.docker.io/")
        return v.removeprefix("library/")
    if kind in ("remote", "git"):
        p = urlsplit(v)
        path = p.path.rstrip("/")
        if kind == "git":
            path = path.removesuffix(".git").lower()
        return f"{(p.hostname or '').lower()}{path}"
    raise ValueError(f"unknown supersedes kind {kind!r}")


@dataclass(frozen=True)
class SupersedeMatch:
    connector_id: str
    title: str
    account_kind: str | None


@dataclass(frozen=True)
class _Entry:
    kind: str
    value: str
    match: SupersedeMatch


class SupersedesIndex:
    def __init__(self, manifests: Iterable[Manifest]) -> None:
        self._entries: list[_Entry] = []
        for m in manifests:
            for s in m.supersedes:
                kind, value = s.key
                self._entries.append(_Entry(kind, normalize(kind, value),
                                            SupersedeMatch(m.id, m.title, m.account_kind)))

    def find(self, kind: str, value: str) -> SupersedeMatch | None:
        try:
            v = normalize(kind, value)
        except ValueError:
            return None
        for e in self._entries:
            if e.kind != kind:
                continue
            if kind == "remote":
                if v == e.value or v.startswith(e.value.rstrip("/") + "/"):
                    return e.match
            elif v == e.value:
                return e.match
        return None

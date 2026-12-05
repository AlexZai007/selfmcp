"""Package registry lookups at install time (ADR 0096): the current version of an npm or
PyPI package pasted without one (it is then pinned), and environment variable names its
README mentions (offered as optional secret slots). One GET to the public registry, only
when the owner (or the owner's AI under full access) installs; never at paste time."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

MAX_BYTES = 8 * 1024 * 1024
ENV_HINT = re.compile(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_(?:TOKEN|API_KEY|KEY|SECRET|PAT))\b")
MAX_HINTS = 8


@dataclass(frozen=True)
class PackageMeta:
    version: str | None
    env_hints: tuple[str, ...] = ()
    summary: str = ""  # the package's one-line description (ADR 0098)


def env_hints(text: str) -> tuple[str, ...]:
    out: list[str] = []
    for m in ENV_HINT.finditer(text or ""):
        if m.group(1) not in out:
            out.append(m.group(1))
        if len(out) >= MAX_HINTS:
            break
    return tuple(out)


def _line(text: object) -> str:
    """One plain line, at most 200 characters."""
    return " ".join(str(text or "").split())[:200]


class RegistryLookup:
    def __init__(self, *, timeout: float = 10.0, client: httpx.AsyncClient | None = None,
                 npm: str = "https://registry.npmjs.org/",
                 pypi: str = "https://pypi.org/pypi/") -> None:
        self.timeout, self._client, self.npm, self.pypi = timeout, client, npm, pypi

    async def _get(self, url: str) -> Any:
        client = self._client or httpx.AsyncClient(timeout=self.timeout,
                                                   follow_redirects=False)
        try:
            r = await client.get(url, headers={"Accept": "application/json"})
            r.raise_for_status()
            if len(r.content) > MAX_BYTES:
                raise ValueError("registry answer too large")
            return r.json()
        finally:
            if self._client is None:
                await client.aclose()

    async def __call__(self, kind: str, ident: str) -> PackageMeta:
        if kind == "npm":
            doc = await self._get(self.npm + quote(ident, safe="@"))
            version = (doc.get("dist-tags") or {}).get("latest")
            readme = str(doc.get("readme") or "")
            if not readme and version:
                readme = str(((doc.get("versions") or {}).get(version) or {}).get("readme")
                             or "")
            return PackageMeta(str(version) if version else None, env_hints(readme),
                               _line(doc.get("description")))
        if kind == "pypi":
            doc = await self._get(f"{self.pypi}{quote(ident)}/json")
            info = doc.get("info") or {}
            return PackageMeta(str(info.get("version") or "") or None,
                               env_hints(str(info.get("description") or "")),
                               _line(info.get("summary")))
        return PackageMeta(None)

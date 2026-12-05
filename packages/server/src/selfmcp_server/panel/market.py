"""The Add MCP marketplace (ADR 0101): public MCP servers with real popularity numbers.

Imported on the server, never in the owner's browser: once a day the app pages the official
MCP Registry (``/v0/servers?version=latest``), then adds weekly downloads from npm
(``api.npmjs.org``) and PyPI (``pypistats.org``) and GitHub stars (``api.github.com``,
a small batch per run: 60 requests an hour without a token). The result is one snapshot
stored in the ``settings`` table; the panel reads the last good snapshot, so the page works
offline and a failed import never replaces a good one. Glama's directory needs an API key
and a per-record attribution, so it is not a source (yet).

Every text from a source is data: shown with ``data-v``, never as panel wording, never
instructions. "Add" turns a ``server.json`` into an ``mcpServers`` snippet for the paste
flow, which then asks only for the keys the server needs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

log = logging.getLogger(__name__)

REGISTRY = "https://registry.modelcontextprotocol.io"
NPM_DOWNLOADS = "https://api.npmjs.org/downloads/point/last-week/"
PYPI_STATS = "https://pypistats.org/api/packages/{}/recent"
GITHUB_REPO = "https://api.github.com/repos/{}"
USER_AGENT = "SelfMCP-marketplace/1"
SETTING_KEY = "panel.market"
REFRESH_EVERY = timedelta(hours=24)
RETRY_AFTER = timedelta(hours=3)
MAX_PAGES = 400  # 100 servers a page (about 25 000 latest versions late 2026)
MAX_ITEMS = 6000
PAGE_PAUSE_S = 0.2  # between registry pages: be a polite client
NPM_BULK = 100  # unscoped names per bulk request
NPM_SCOPED_MAX = 500
PYPI_MAX = 80
PYPI_PAUSE_S = 1.0
GITHUB_MAX = 50  # stays under the unauthenticated 60/hour
DESC_MAX = 200
CATEGORIES = ("dev", "data", "search", "files", "chat", "productivity", "cloud", "finance",
              "ai", "design", "other")
_WORDS: dict[str, tuple[str, ...]] = {
    "dev": ("github", "gitlab", "git ", "code", "docker", "kubernetes", "k8s", "ci ", "deploy",
            "npm", "sentry", "debug", "terminal", "shell", "api testing", "linear", "jira"),
    "data": ("database", "sql", "postgres", "mysql", "mongo", "redis", "sqlite", "bigquery",
             "snowflake", "analytics", "duckdb", "supabase", "clickhouse", "elastic"),
    "search": ("search", "browser", "scrap", "crawl", "fetch", "web page", "playwright",
               "puppeteer", "news", "wikipedia", "youtube"),
    "files": ("file", "drive", "dropbox", "pdf", "document", "s3", "storage", "markdown",
              "obsidian", "notes"),
    "chat": ("email", "mail", "slack", "telegram", "discord", "whatsapp", "sms", "message",
             "teams", "chat"),
    "productivity": ("notion", "calendar", "todo", "task", "trello", "asana", "clickup",
                     "spreadsheet", "sheets", "airtable", "crm", "hubspot", "salesforce"),
    "cloud": ("aws", "azure", "gcp", "google cloud", "cloudflare", "vercel", "netlify",
              "terraform", "hetzner", "digitalocean"),
    "finance": ("stripe", "payment", "finance", "stock", "crypto", "bank", "invoice",
                "accounting", "price", "trading"),
    "ai": ("memory", "llm", "openai", "embedding", "vector", "rag", "agent", "prompt",
           "reasoning", "thinking", "image generation"),
    "design": ("figma", "design", "canva", "image", "svg", "color", "3d", "blender"),
}
_SAFE_NAME = re.compile(r"[^a-z0-9_]+")


@dataclass(frozen=True)
class MarketItem:
    name: str  # registry name, e.g. io.github.owner/server
    title: str
    description: str
    publisher: str
    kind: str  # npm | pypi | oci | remote
    package: str  # package id, image or URL
    version: str
    updated: str  # ISO date
    repo: str  # https URL or ""
    needs_key: bool
    keys: tuple[str, ...]
    category: str
    downloads: int | None = None  # last week
    stars: int | None = None
    verified: str = ""  # the curated catalog id when it is one of ours

    @property
    def score(self) -> int:
        return (self.downloads or 0) + (self.stars or 0) * 40

    def paste(self) -> str:
        """An ``mcpServers`` snippet the paste flow understands; empty values for keys."""
        tail = self.name.rsplit("/", 1)[-1].lower()
        if tail in ("mcp", "server", "mcp-server", "mcp_server", "mcpserver"):
            tail = self.title.lower()
        short = _SAFE_NAME.sub("_", tail).strip("_")[:24]
        env = {k: "" for k in self.keys}
        spec: dict[str, Any]
        if self.kind == "npm":
            spec = {"command": "npx", "args": ["-y", f"{self.package}@{self.version}"
                                               if self.version else self.package]}
        elif self.kind == "pypi":
            spec = {"command": "uvx", "args": [f"{self.package}=={self.version}"
                                               if self.version else self.package]}
        elif self.kind == "oci":
            spec = {"command": "docker", "args": ["run", "-i", "--rm", self.package]}
        else:
            spec = {"type": "http", "url": self.package}
            if env:
                spec["headers"] = env
                env = {}
        if env:
            spec["env"] = env
        return json.dumps({"mcpServers": {short or "server": spec}}, indent=2)


@dataclass
class Snapshot:
    fetched_at: str = ""
    items: list[MarketItem] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)  # source -> ok | error code

    def to_json(self) -> dict[str, Any]:
        return {"fetched_at": self.fetched_at, "sources": self.sources,
                "items": [asdict(i) for i in self.items]}

    @classmethod
    def from_json(cls, doc: Any) -> Snapshot:
        if not isinstance(doc, dict):
            return cls()
        items = []
        for raw in doc.get("items") or ():
            try:
                raw = dict(raw)
                raw["keys"] = tuple(raw.get("keys") or ())
                items.append(MarketItem(**raw))
            except TypeError:
                continue
        return cls(str(doc.get("fetched_at") or ""), items, dict(doc.get("sources") or {}))


# ------------------------------------------------------------------ server.json -> item

def category_of(text: str) -> str:
    t = f" {text.lower()} "
    best, hits = "other", 0
    for cat, words in _WORDS.items():
        n = sum(1 for w in words if w in t)
        if n > hits:
            best, hits = cat, n
    return best


def _publisher(name: str, repo: str) -> str:
    m = re.match(r"https://github\.com/([^/]+)/", repo)
    if m:
        return m.group(1)
    head = name.split("/", 1)[0]
    parts = head.split(".")
    if parts[:2] == ["io", "github"] and len(parts) > 2:
        return parts[2]
    return ".".join(reversed(parts)) if len(parts) > 1 else head


def _https(v: Any) -> str:
    return v if isinstance(v, str) and v.startswith("https://") and len(v) < 400 else ""


def item_of(entry: Mapping[str, Any]) -> MarketItem | None:
    """One registry list entry (``{"server": ..., "_meta": ...}``) to an item, or None
    when it cannot be added (no package and no remote) or is not active."""
    doc = entry.get("server") if isinstance(entry.get("server"), dict) else entry
    if not isinstance(doc, dict):
        return None
    meta = (entry.get("_meta") or {}).get("io.modelcontextprotocol.registry/official") or {}
    if isinstance(meta, dict) and meta.get("status", "active") != "active":
        return None
    name = str(doc.get("name") or "")[:200]
    if not name:
        return None
    keys: list[str] = []
    kind = package = ""
    needs = False
    for pkg in doc.get("packages") or ():
        if not isinstance(pkg, dict):
            continue
        rt = pkg.get("registryType")
        if rt in ("npm", "pypi", "oci") and isinstance(pkg.get("identifier"), str):
            kind, package = rt, pkg["identifier"][:200]
            for ev in pkg.get("environmentVariables") or ():
                if isinstance(ev, dict) and isinstance(ev.get("name"), str):
                    if ev.get("isSecret") or ev.get("isRequired"):
                        keys.append(ev["name"][:64])
                    needs = needs or bool(ev.get("isSecret"))
            break
    if not kind:
        for rem in doc.get("remotes") or ():
            if isinstance(rem, dict) and _https(rem.get("url")):
                kind, package = "remote", rem["url"]
                for h in rem.get("headers") or ():
                    if isinstance(h, dict) and isinstance(h.get("name"), str) and (
                            h.get("isSecret") or h.get("isRequired")):
                        keys.append(h["name"][:64])
                        needs = True
                break
    if not kind:
        return None
    repo = _https((doc.get("repository") or {}).get("url")) if isinstance(
        doc.get("repository"), dict) else ""
    desc = " ".join(str(doc.get("description") or "").split())[:DESC_MAX]
    title = " ".join(str(doc.get("title") or name.rsplit("/", 1)[-1]).split())[:80]
    updated = str((meta or {}).get("updatedAt") or (meta or {}).get("publishedAt") or "")[:10]
    return MarketItem(name=name, title=title, description=desc,
                      publisher=_publisher(name, repo)[:60], kind=kind, package=package,
                      version=str(doc.get("version") or "")[:40], updated=updated,
                      repo=repo, needs_key=needs or bool(keys), keys=tuple(dict.fromkeys(keys)),
                      category=category_of(f"{title} {desc}"))


def mark_verified(items: Sequence[MarketItem], curated: Sequence[Any]) -> list[MarketItem]:
    """Items whose package is one of our curated catalog entries are ``verified``."""
    by_pkg: dict[str, str] = {}
    for c in curated:
        src = str(getattr(c, "source", "") or "")
        what = src.split(" ", 1)[1] if " " in src else ""
        if what:
            by_pkg[what.lower()] = c.id
    from dataclasses import replace

    return [replace(i, verified=by_pkg.get(i.package.lower(), "")) for i in items]


# ------------------------------------------------------------------ the import

Get = Callable[[str, Mapping[str, Any] | None], Awaitable[Any]]


async def fetch_registry(get: Get, *, max_pages: int = MAX_PAGES,
                         pause: float = PAGE_PAUSE_S) -> list[MarketItem]:
    out: dict[str, MarketItem] = {}
    cursor: str | None = None
    for _ in range(max_pages):
        params: dict[str, Any] = {"limit": 100, "version": "latest"}
        if cursor:
            params["cursor"] = cursor
        body = await get(f"{REGISTRY}/v0/servers", params)
        if not isinstance(body, dict):
            break
        for entry in body.get("servers") or ():
            it = item_of(entry) if isinstance(entry, dict) else None
            if it is not None:
                out[it.name] = it
        cursor = (body.get("metadata") or {}).get("nextCursor")
        if not cursor:
            break
        await asyncio.sleep(pause)
    return list(out.values())


async def npm_downloads(get: Get, names: Sequence[str]) -> dict[str, int]:
    got: dict[str, int] = {}
    plain = [n for n in names if not n.startswith("@")]
    for i in range(0, len(plain), NPM_BULK):
        body = await get(NPM_DOWNLOADS + ",".join(plain[i:i + NPM_BULK]), None)
        if isinstance(body, dict):
            if "downloads" in body and "package" in body:  # a batch of one
                body = {body["package"]: body}
            for k, v in body.items():
                if isinstance(v, dict) and isinstance(v.get("downloads"), int):
                    got[k] = v["downloads"]
    sem = asyncio.Semaphore(4)

    async def one(n: str) -> None:
        async with sem:
            body = await get(NPM_DOWNLOADS + n, None)
        if isinstance(body, dict) and isinstance(body.get("downloads"), int):
            got[n] = body["downloads"]

    await asyncio.gather(*(one(n) for n in
                           [n for n in names if n.startswith("@")][:NPM_SCOPED_MAX]))
    return got


async def pypi_downloads(get: Get, names: Sequence[str],
                         pause: float = PYPI_PAUSE_S) -> dict[str, int]:
    got: dict[str, int] = {}
    for n in list(names)[:PYPI_MAX]:
        body = await get(PYPI_STATS.format(n), None)
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and isinstance(data.get("last_week"), int):
            got[n] = data["last_week"]
        await asyncio.sleep(pause)
    return got


async def github_stars(get: Get, repos: Sequence[str]) -> dict[str, int]:
    got: dict[str, int] = {}
    for url in list(repos)[:GITHUB_MAX]:
        m = re.match(r"https://github\.com/([^/]+/[^/#?]+)", url)
        if not m:
            continue
        body = await get(GITHUB_REPO.format(m.group(1).removesuffix(".git")), None)
        if body == "rate_limited":
            break
        if isinstance(body, dict) and isinstance(body.get("stargazers_count"), int):
            got[url] = body["stargazers_count"]
    return got


async def build(get: Get, previous: Snapshot, curated: Sequence[Any], now: datetime,
                *, max_pages: int = MAX_PAGES, pause: float = PAGE_PAUSE_S) -> Snapshot:
    """A new snapshot. Numbers a source did not answer this time keep their old value."""
    from dataclasses import replace

    sources: dict[str, str] = {}
    try:
        items = await fetch_registry(get, max_pages=max_pages, pause=pause)
        sources["registry"] = "ok"
    except Exception as exc:  # the old snapshot stays
        log.warning("marketplace: registry import failed: %s", type(exc).__name__)
        return replace_sources(previous, {"registry": "failed"})
    if not items:
        return replace_sources(previous, {"registry": "empty"})
    old = {i.name: i for i in previous.items}
    items = [replace(i, downloads=old[i.name].downloads, stars=old[i.name].stars)
             if i.name in old else i for i in items]
    for src, run in (("npm", _npm), ("pypi", _pypi), ("github", _github)):
        try:
            items = await run(get, items, pause)
            sources[src] = "ok"
        except Exception as exc:
            log.warning("marketplace: %s failed: %s", src, type(exc).__name__)
            sources[src] = "failed"
    items = mark_verified(items, curated)
    # popularity first; then a package (it runs here) and a public repository
    items.sort(key=lambda i: (-i.score, i.kind == "remote", not i.repo, i.title.lower()))
    return Snapshot(now.isoformat(), items[:MAX_ITEMS], sources)


def replace_sources(s: Snapshot, sources: dict[str, str]) -> Snapshot:
    return Snapshot(s.fetched_at, s.items, {**s.sources, **sources})


async def _npm(get: Get, items: list[MarketItem], _pause: float) -> list[MarketItem]:
    from dataclasses import replace

    got = await npm_downloads(get, sorted({i.package for i in items if i.kind == "npm"}))
    return [replace(i, downloads=got.get(i.package, i.downloads)) if i.kind == "npm" else i
            for i in items]


async def _pypi(get: Get, items: list[MarketItem], pause: float) -> list[MarketItem]:
    from dataclasses import replace

    names = sorted({i.package for i in items if i.kind == "pypi"},
                   key=lambda n: next((i.downloads is not None for i in items
                                       if i.package == n), False))
    got = await pypi_downloads(get, names, pause=min(pause * 5, PYPI_PAUSE_S))
    return [replace(i, downloads=got.get(i.package, i.downloads)) if i.kind == "pypi" else i
            for i in items]


async def _github(get: Get, items: list[MarketItem], _pause: float) -> list[MarketItem]:
    from dataclasses import replace

    # never-seen repos first, then the most downloaded: the stars fill in over a few days
    todo = sorted({i.repo for i in items if i.repo.startswith("https://github.com/")},
                  key=lambda r: min(((i.stars is not None, -(i.downloads or 0))
                                     for i in items if i.repo == r), default=(True, 0)))
    got = await github_stars(get, todo)
    return [replace(i, stars=got.get(i.repo, i.stars)) for i in items]


def http_get(client: Any, *, github_token: str | None = None) -> Get:
    """A ``Get`` over an ``httpx.AsyncClient``: JSON or None, ``"rate_limited"`` on 403/429
    from GitHub. Only public GET requests; nothing about the owner is sent."""

    async def get(url: str, params: Mapping[str, Any] | None) -> Any:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if github_token and url.startswith("https://api.github.com/"):
            headers["Authorization"] = f"Bearer {github_token}"
        r = await client.get(url, params=dict(params or {}), headers=headers, timeout=30.0,
                             follow_redirects=False)
        if r.status_code in (403, 429) and "github" in url:
            return "rate_limited"
        if r.status_code != 200 or len(r.content) > 8 * 1024 * 1024:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    return get


# ------------------------------------------------------------------ storage + service

class MemoryMarketStore:
    def __init__(self, snapshot: Snapshot | None = None) -> None:
        self.doc: Any = snapshot.to_json() if snapshot else None

    async def load(self) -> Any:
        return self.doc

    async def save(self, doc: Any) -> None:
        self.doc = doc


class PgMarketStore:
    """The snapshot as one ``settings`` row (JSONB): no table of its own."""

    def __init__(self, engine: Callable[[], Any]) -> None:
        self.engine = engine

    async def load(self) -> Any:
        from sqlalchemy import text

        async with self.engine().connect() as conn:
            r = (await conn.execute(text("SELECT value_json FROM settings WHERE key = :k"),
                                    {"k": SETTING_KEY})).first()
        return r[0] if r else None

    async def save(self, doc: Any) -> None:
        from sqlalchemy import text

        async with self.engine().begin() as conn:
            await conn.execute(text(
                "INSERT INTO settings (key, value_json, updated_at) VALUES "
                "(:k, CAST(:v AS jsonb), now()) ON CONFLICT (key) DO UPDATE SET "
                "value_json = EXCLUDED.value_json, updated_at = now()"),
                {"k": SETTING_KEY, "v": json.dumps(doc)})


class Market:
    """What the Add MCP page reads; ``refresh`` runs the import (daily loop or button)."""

    def __init__(self, store: Any, *, get: Get | None = None,
                 curated: Callable[[], Awaitable[Sequence[Any]]] | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self.get = get
        self.curated = curated
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._cache: tuple[str, Snapshot] | None = None
        self._lock = asyncio.Lock()
        self.running = False
        self.last_try: datetime | None = None

    async def snapshot(self) -> Snapshot:
        doc = await self.store.load()
        stamp = str((doc or {}).get("fetched_at") or "") if isinstance(doc, dict) else ""
        if self._cache is None or self._cache[0] != stamp:
            self._cache = (stamp, Snapshot.from_json(doc))
        return self._cache[1]

    async def due(self) -> bool:
        snap = await self.snapshot()
        now = self.clock()
        if self.last_try is not None and now - self.last_try < RETRY_AFTER:
            return False
        if not snap.fetched_at:
            return True
        try:
            return now - datetime.fromisoformat(snap.fetched_at) >= REFRESH_EVERY
        except ValueError:
            return True

    async def refresh(self, **kw: Any) -> Snapshot:
        if self.get is None:
            return await self.snapshot()
        async with self._lock:
            self.running = True
            self.last_try = self.clock()
            try:
                prev = await self.snapshot()
                curated = list(await self.curated()) if self.curated else []
                snap = await build(self.get, prev, curated, self.clock(), **kw)
                await self.store.save(snap.to_json())
                return snap
            finally:
                self.running = False


PAGE_SIZE = 30


def view(snap: Snapshot, *, q: str = "", cat: str = "", sort: str = "popular",
         limit: int = PAGE_SIZE) -> dict[str, Any]:
    """What the page shows: the Popular row, category counts and the filtered list."""
    items = snap.items
    counts = {c: 0 for c in CATEGORIES}
    for i in items:
        counts[i.category] = counts.get(i.category, 0) + 1
    shown = items
    if cat in counts:
        shown = [i for i in shown if i.category == cat]
    if q:
        ql = q.lower()
        shown = [i for i in shown
                 if ql in f"{i.name} {i.title} {i.description} {i.package}".lower()]
    if sort == "recent":
        shown = sorted(shown, key=lambda i: i.updated, reverse=True)
    elif sort == "stars":
        shown = sorted(shown, key=lambda i: -(i.stars or 0))
    popular = [i for i in items if i.downloads or i.stars][:6]
    return {"popular": popular, "counts": counts, "rows": shown[:limit],
            "total": len(shown), "all": len(items)}

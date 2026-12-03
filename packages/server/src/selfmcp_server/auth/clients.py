"""OAuth clients: CIMD (URL client ids), DCR (RFC 7591) and lookup (ARCH §5.1).

Identity shown on consent = the CIMD URL host, or "self-registered, unverified" for DCR.
Verified badge: CIMD host on the trusted list, or redirect URIs that only reach claude.ai.
A client verified by its redirect is shown by that return address; the name it registered
is always labelled as chosen by the app (M2a review #3).
Family (drives the default mode, ARCH §3.6) is a UX hint and never a permission.
"""

from __future__ import annotations

import asyncio
import hmac
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from selfmcp_core.clock import Clock
from selfmcp_core.contracts import ClientFamily
from selfmcp_server.auth.cimd import CimdError, CimdFetcher, is_cimd_client_id
from selfmcp_server.auth.config import AuthConfig
from selfmcp_server.auth.crypto import new_secret, secret_digest
from selfmcp_server.auth.ratelimit import SlidingWindow
from selfmcp_server.auth.records import ClientRec
from selfmcp_server.auth.redirects import is_loopback, redirect_matches, valid_redirect_uri
from selfmcp_server.auth.store import AuthStore

AUTH_METHODS = ("none", "client_secret_post")
GRANT_TYPES = frozenset({"authorization_code", "refresh_token"})
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


class ClientError(Exception):
    def __init__(self, error: str, description: str) -> None:
        super().__init__(description)
        self.error, self.description = error, description


@dataclass(frozen=True)
class ClientInfo:
    rec_id: uuid.UUID
    client_id: str
    kind: str                       # cimd | dcr | static
    name: str
    redirect_uris: tuple[str, ...]
    auth_method: str                # none | client_secret_post
    secret_sha256: str | None
    verified: bool
    family: ClientFamily
    identity: str                   # what consent shows as "who is asking"
    # How ``verified`` was established: "cimd" (trusted metadata host), "redirect" (every
    # redirect URI is a known claude.ai callback) or None. Only a "cimd" name is vouched
    # for; a "redirect" client's name is still chosen by whoever registered it.
    verified_by: str | None = None

    @property
    def name_verified(self) -> bool:
        return self.verified_by == "cimd"

    def match_redirect(self, requested: str | None) -> str | None:
        """Effective redirect URI, or None if the request must not be redirected."""
        if requested is None:
            return self.redirect_uris[0] if len(self.redirect_uris) == 1 else None
        if any(redirect_matches(r, requested) for r in self.redirect_uris):
            return requested
        return None

    def check_secret(self, secret: str | None) -> bool:
        if self.auth_method == "none":
            return True
        if not secret or not self.secret_sha256:
            return False
        return hmac.compare_digest(secret_digest(secret), self.secret_sha256)


def _host_in(host: str, hosts: list[str]) -> bool:
    return any(host == h or host.endswith("." + h) for h in hosts)


def clean_name(value: Any, fallback: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return fallback
    return _CTRL.sub("", value).strip()[:80]


class ClientRegistry:
    def __init__(self, store: AuthStore, fetcher: CimdFetcher, config: AuthConfig,
                 clock: Clock) -> None:
        self.store, self.fetcher, self.config, self.clock = store, fetcher, config, clock
        self.fetch_limit = SlidingWindow(config.cimd_per_ip_per_hour, 3600, clock)
        self._fetch_slots = asyncio.Semaphore(config.cimd_concurrency)

    # ---- classification
    def family_for(self, kind: str, client_id: str, redirect_uris: list[str],
                   name: str) -> ClientFamily:
        cfg = self.config
        if redirect_uris and all(r in cfg.claude_web_redirect_uris for r in redirect_uris):
            return "claude-web"
        if kind == "cimd":
            host = urlsplit(client_id).hostname or ""
            if _host_in(host, cfg.claude_code_hosts):
                return "claude-code"
            if _host_in(host, cfg.codex_hosts):
                return "codex"
        lowered = name.lower()
        if all(is_loopback(r) for r in redirect_uris):
            if "claude code" in lowered or lowered.startswith("claude-code"):
                return "claude-code"
            if "codex" in lowered:
                return "codex"
        return "other"

    def verified_for(self, kind: str, client_id: str, redirect_uris: list[str]) -> bool:
        return self.verified_how(kind, client_id, redirect_uris) is not None

    def verified_how(self, kind: str, client_id: str, redirect_uris: list[str]) -> str | None:
        if kind == "cimd" and _host_in(urlsplit(client_id).hostname or "",
                                       self.config.verified_cimd_hosts):
            return "cimd"
        if redirect_uris and all(r in self.config.claude_web_redirect_uris
                                 for r in redirect_uris):
            return "redirect"
        return None

    def _info(self, rec: ClientRec) -> ClientInfo:
        md = rec.metadata
        uris = [str(r) for r in md.get("redirect_uris", [])]
        if rec.kind == "cimd":
            identity = urlsplit(rec.client_id).hostname or rec.client_id
            name = clean_name(md.get("client_name"), identity)
        else:
            name = clean_name(md.get("client_name"), "Unnamed client")
            identity = "self-registered, unverified" if rec.kind == "dcr" else "pre-registered"
        how = self.verified_how(rec.kind, rec.client_id, uris)
        if how == "redirect":
            # Verified by where the code goes, not by the name it registered with.
            hosts = sorted({urlsplit(u).hostname or "" for u in uris})
            identity = f"{', '.join(hosts)} (verified by its return address" + (
                ", self-registered)" if rec.kind == "dcr" else ")")
        return ClientInfo(
            rec_id=rec.id, client_id=rec.client_id, kind=rec.kind, name=name,
            redirect_uris=tuple(uris), auth_method=md.get("token_endpoint_auth_method", "none"),
            secret_sha256=md.get("client_secret_sha256"),
            verified=how is not None, verified_by=how,
            family=self.family_for(rec.kind, rec.client_id, uris, name), identity=identity)

    # ---- lookup
    async def get(self, client_id: str, *, fetch: bool = True,
                  ip: str | None = None) -> ClientInfo | None:
        """Known client, fetching/refreshing CIMD documents as needed. Raises ClientError.

        A fetch (cache miss) counts against the per-IP CIMD window of ``ip`` and waits for
        one of ``cimd_concurrency`` global slots.
        """
        rec = await self.store.get_client(client_id)
        if not is_cimd_client_id(client_id):
            return self._info(rec) if rec else None
        now = self.clock.now()
        fetched = _ts(rec.metadata.get("_fetched_at")) if rec else None
        if rec and fetched and now - fetched < timedelta(seconds=self.config.cimd_cache_s):
            return self._info(rec)
        if not fetch:
            return self._info(rec) if rec else None
        stale_ok = timedelta(seconds=self.config.cimd_stale_ok_s)
        stale = rec is not None and fetched is not None and now - fetched < stale_ok
        if ip is not None and not self.fetch_limit.hit(ip):
            if stale and rec is not None:
                return self._info(rec)
            raise ClientError("invalid_client", "too many client metadata lookups, "
                              "try again later")
        try:
            async with self._fetch_slots:
                doc = await self.fetcher.fetch(client_id)
        except CimdError as exc:
            if stale and rec is not None:
                return self._info(rec)
            raise ClientError("invalid_client", f"client metadata: {exc}") from exc
        keep = ("client_id", "client_name", "client_uri", "logo_uri", "redirect_uris",
                "grant_types", "response_types", "token_endpoint_auth_method", "scope")
        md: dict[str, Any] = {k: doc[k] for k in keep if k in doc}
        md["_fetched_at"] = now.isoformat()
        uris = [str(r) for r in md["redirect_uris"]]
        if rec is None:  # a new row: drop unused CIMD/DCR rows first (bounded table)
            await self.store.gc_clients(now - timedelta(seconds=self.config.dcr_gc_after_s))
        saved = await self.store.save_client(ClientRec(
            id=rec.id if rec else uuid.uuid4(), client_id=client_id, kind="cimd", metadata=md,
            verified=self.verified_for("cimd", client_id, uris),
            created_at=rec.created_at if rec else now))
        return self._info(saved)

    # ---- DCR (RFC 7591)
    async def register(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ClientError("invalid_client_metadata", "body must be a JSON object")
        uris = body.get("redirect_uris")
        if (not isinstance(uris, list) or not uris or len(uris) > 10
                or not all(isinstance(r, str) and valid_redirect_uri(r) for r in uris)):
            raise ClientError("invalid_redirect_uri",
                              "redirect_uris must list https or http-loopback URIs")
        method = body.get("token_endpoint_auth_method", "none")
        if method not in AUTH_METHODS:
            raise ClientError("invalid_client_metadata",
                              f"token_endpoint_auth_method must be one of {list(AUTH_METHODS)}")
        grants = body.get("grant_types", ["authorization_code", "refresh_token"])
        if not isinstance(grants, list) or not set(grants) <= GRANT_TYPES:
            raise ClientError("invalid_client_metadata", "unsupported grant_types")
        rtypes = body.get("response_types", ["code"])
        if rtypes != ["code"]:
            raise ClientError("invalid_client_metadata", "response_types must be [\"code\"]")
        now = self.clock.now()
        await self.store.gc_clients(now - timedelta(seconds=self.config.dcr_gc_after_s))
        client_id = "dcr_" + new_secret(16)
        name = clean_name(body.get("client_name"), "Unnamed client")
        md: dict[str, Any] = {"client_name": name, "redirect_uris": uris,
                              "grant_types": grants, "response_types": rtypes,
                              "token_endpoint_auth_method": method}
        if isinstance(body.get("scope"), str):
            md["scope"] = body["scope"][:500]
        secret = None
        if method == "client_secret_post":
            secret = new_secret(32)
            md["client_secret_sha256"] = secret_digest(secret)
        await self.store.save_client(ClientRec(
            id=uuid.uuid4(), client_id=client_id, kind="dcr", metadata=md,
            verified=self.verified_for("dcr", client_id, uris), created_at=now))
        out = {k: v for k, v in md.items() if k != "client_secret_sha256"}
        out.update(client_id=client_id, client_id_issued_at=int(now.timestamp()))
        if secret:
            out.update(client_secret=secret, client_secret_expires_at=0)
        return out


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)

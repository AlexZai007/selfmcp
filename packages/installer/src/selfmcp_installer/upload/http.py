"""``InstallerApi`` over HTTP: the server's ``/setup/api/*`` installer routes (ADR 0071).

Wire format (JSON unless noted; bearer = the owner session from ``sign_in``):
``POST /setup/api/session`` ``{password, code, vault_password?}`` → ``{session,
session_id, factor, authenticated_at, expires_at}`` (no bearer: this is the sign-in)
``POST /setup/api/devices`` ``{name, os, facts}`` → ``{id, name, accepted, dropped}``
``POST /setup/api/devices/<id>/tokens`` ``{purpose, client?, ttl_days}`` → ``{token,
connection_id, device_id, scopes, purpose, expires_at}``
``POST /setup/api/vault/items`` ``{title, value, kind}`` → ``{ref}``;
``POST /setup/api/vault/items/read`` ``{ref}`` → ``{value}``
``POST /setup/api/vault/documents`` ``{title, filename, data (base64)}`` → ``{ref}``
``POST /setup/api/drafts`` ``{manifest, secret_refs, origin}`` → ``{id}``
``GET  /setup/api/connections`` → ``{connections: [...]}``
``PUT  /setup/api/files?path=<server path>`` raw bytes → ``{sha256}``
``GET  /setup/api/manifest`` → ``{files: {server_path: sha256}}``
``GET  /setup/api/backup/status`` → ``{target, verified_at}``
Errors: 4xx/5xx ``{"error": "<plain reason>", "reauth"?: true}``.

A ``reauth`` answer (the session is gone or too old for an owner act) calls ``reauth``
once — the wizard asks for the password and a new code — and repeats the call with the
new session; callers keep passing the old ``OwnerSession``, which maps to the new one.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from selfmcp_installer.contracts.types import ClientId
from selfmcp_installer.device.hub import (
    ConnectionInfo,
    FactValues,
    HubError,
    HubUnavailable,
    IssuedToken,
    OwnerSession,
    RegisteredDevice,
    TokenPurpose,
)
from selfmcp_installer.upload.api import BackupStatus

API = "/setup/api"
NO_ROUTES = ("this SelfMCP server does not offer the installer API (it is older than "
             "this installer); update the server, then press Retry")
ClientFactory = Callable[[], httpx.AsyncClient]
Reauth = Callable[[], Awaitable[OwnerSession]]


class SessionExpired(HubUnavailable):
    """The server wants a new sign-in and there was no way to get one."""


def server_origin(url: str) -> str:
    u = urlsplit(url)
    if u.scheme not in ("https", "http") or not u.hostname:
        raise HubError(f"not a server address: {url!r}")
    if u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost"):
        raise HubError("the installer API needs https except on this computer")
    return f"{u.scheme}://{u.netloc}"


def _dt(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


CONNECT_TIMEOUT = 600.0  # an MCP install may pull its package on the server first


class HttpInstallerApi:
    """Implements ``upload.api.InstallerApi`` (``HubApi`` + ``ContentApi``)."""

    def __init__(self, server_url: str, *, client: ClientFactory | None = None,
                 reauth: Reauth | None = None, timeout: float = 120.0) -> None:
        self.origin = server_origin(server_url)
        self._factory = client or (lambda: httpx.AsyncClient(timeout=timeout,
                                                             follow_redirects=False))
        self._client: httpx.AsyncClient | None = None
        self.reauth = reauth
        self._renewed: dict[str, OwnerSession] = {}

    @property
    def http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = self._factory()
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ plumbing

    def current(self, owner: OwnerSession) -> OwnerSession:
        seen: set[str] = set()
        while owner.session_id in self._renewed and owner.session_id not in seen:
            seen.add(owner.session_id)
            owner = self._renewed[owner.session_id]
        return owner

    async def _send(self, method: str, path: str, *, bearer: str | None,
                    json: Mapping[str, Any] | None = None, content: bytes | None = None,
                    params: Mapping[str, str] | None = None,
                    timeout: float | None = None) -> httpx.Response:  # noqa: ASYNC109
        headers = {"Accept": "application/json"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
        try:
            extra: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
            return await self.http.request(method, f"{self.origin}{API}{path}", json=json,
                                           content=content, params=params, headers=headers,
                                           **extra)
        except httpx.HTTPError as e:
            raise HubUnavailable(f"your server did not answer ({type(e).__name__}); check that it "
                           "is running and press Retry") from None

    @staticmethod
    def _data(r: httpx.Response) -> dict[str, Any]:
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    async def _call(self, owner: OwnerSession, method: str, path: str, *,
                    json: Mapping[str, Any] | None = None, content: bytes | None = None,
                    params: Mapping[str, str] | None = None,
                    timeout: float | None = None) -> dict[str, Any]:  # noqa: ASYNC109
        for attempt in (1, 2):
            sess = self.current(owner)
            r = await self._send(method, path, bearer=sess.cookie.get_secret_value(),
                                 json=json, content=content, params=params, timeout=timeout)
            data = self._data(r)
            if r.status_code in (401, 423) and data.get("reauth") and attempt == 1:
                if self.reauth is None:
                    raise SessionExpired(str(data.get("error") or "sign in again"))
                self._renewed[sess.session_id] = await self.reauth()
                continue
            if r.status_code == 404 and "error" not in data:
                raise HubUnavailable(NO_ROUTES)
            if r.status_code >= 400:
                raise HubError(str(data.get("error") or f"server refused (HTTP "
                                                         f"{r.status_code})"))
            return data
        raise SessionExpired("sign in again")  # pragma: no cover - loop returns or raises

    # ------------------------------------------------------------------ sign-in

    async def sign_in(self, password: SecretStr, code: str,
                      vault_password: SecretStr | None = None) -> OwnerSession:
        body: dict[str, Any] = {"password": password.get_secret_value(),
                                "code": code.strip().replace(" ", "")}
        if vault_password is not None:
            body["vault_password"] = vault_password.get_secret_value()
        r = await self._send("POST", "/session", bearer=None, json=body)
        data = self._data(r)
        if r.status_code == 404 and "error" not in data:
            raise HubUnavailable(NO_ROUTES)
        if r.status_code >= 400 or not data.get("session"):
            raise HubError(str(data.get("error") or f"sign-in refused (HTTP "
                                                     f"{r.status_code})"))
        when = _dt(data.get("authenticated_at"))
        factor: Literal["passkey", "totp"] = ("passkey" if data.get("factor") == "passkey"
                                              else "totp")
        return OwnerSession(session_id=str(data.get("session_id") or ""),
                            authenticated_at=when or datetime.now().astimezone(),
                            factor=factor, cookie=SecretStr(str(data["session"])))

    async def sign_out(self, owner: OwnerSession) -> None:
        """End this session and every session that replaced it (best effort: a server
        restart has already forgotten them)."""
        chain = [owner]
        while chain[-1].session_id in self._renewed and len(chain) < 32:
            chain.append(self._renewed[chain[-1].session_id])
        for sess in chain:
            try:
                await self._send("DELETE", "/session",
                                 bearer=sess.cookie.get_secret_value())
            except HubError:
                return

    # ------------------------------------------------------------------ HubApi

    async def register_device(self, owner: OwnerSession, *, name: str, os: str,
                              facts: FactValues) -> RegisteredDevice:
        d = await self._call(owner, "POST", "/devices", json={
            "name": name, "os": os,
            "facts": {k: (v if isinstance(v, str) else list(v)) for k, v in facts.items()}})
        return RegisteredDevice(UUID(str(d["id"])), str(d["name"]), int(d["accepted"]),
                                int(d["dropped"]))

    async def put_local_entries(self, owner: OwnerSession, *, device_id: UUID,
                                entries: Mapping[str, Any]) -> int:
        """ADR 0085: the local MCPs kept on this computer, without values."""
        d = await self._call(owner, "PUT", f"/devices/{device_id}/local-mcps",
                             json={"entries": dict(entries)})
        return int(d.get("accepted") or 0)

    async def issue_token(self, owner: OwnerSession, *, device_id: UUID,
                          purpose: TokenPurpose, client: ClientId | None = None,
                          ttl_days: int = 365) -> IssuedToken:
        body: dict[str, Any] = {"purpose": purpose, "ttl_days": ttl_days}
        if client is not None:
            body["client"] = client
        d = await self._call(owner, "POST", f"/devices/{device_id}/tokens", json=body)
        dev = d.get("device_id")
        got = d.get("purpose")
        return IssuedToken(token=SecretStr(str(d["token"])),
                           connection_id=UUID(str(d["connection_id"])),
                           device_id=UUID(str(dev)) if dev else None,
                           scopes=frozenset(str(s) for s in d.get("scopes") or ()),
                           purpose=got if got in ("helper", "verify", "local_client")
                           else purpose,
                           expires_at=_dt(d.get("expires_at")))

    async def put_secret(self, owner: OwnerSession, *, title: str, value: SecretStr,
                         kind: str = "personal") -> str:
        d = await self._call(owner, "POST", "/vault/items", json={
            "title": title, "value": value.get_secret_value(), "kind": kind})
        return str(d["ref"])

    async def read_secret(self, owner: OwnerSession, ref: str) -> SecretStr:
        d = await self._call(owner, "POST", "/vault/items/read", json={"ref": ref})
        return SecretStr(str(d["value"]))

    async def create_draft(self, owner: OwnerSession, *, manifest: Mapping[str, Any],
                           secret_refs: Mapping[str, str], origin: str) -> str:
        d = await self._call(owner, "POST", "/drafts", json={
            "manifest": dict(manifest), "secret_refs": dict(secret_refs), "origin": origin})
        return str(d["id"])

    async def connect_entry(self, owner: OwnerSession, *, entry: str,
                            files: Sequence[Mapping[str, str]] = (),
                            origin: str = "") -> dict[str, Any]:
        """ADR 0103: one client MCP entry through the server's connect path (values to
        the vault there, installed at once). Installing may pull a package: long wait."""
        return await self._call(owner, "POST", "/connect", json={
            "entry": entry, "files": [dict(f) for f in files], "origin": origin},
            timeout=CONNECT_TIMEOUT)

    async def connections(self, owner: OwnerSession) -> Sequence[ConnectionInfo]:
        d = await self._call(owner, "GET", "/connections")
        out: list[ConnectionInfo] = []
        for c in d.get("connections") or ():
            dev = c.get("device_id")
            out.append(ConnectionInfo(
                connection_id=UUID(str(c["connection_id"])),
                device_id=UUID(str(dev)) if dev else None,
                client_family=str(c.get("client_family") or "other"),
                scopes=frozenset(str(s) for s in c.get("scopes") or ()),
                device_kind=str(c.get("device_kind") or "computer"),
                last_call_at=_dt(c.get("last_call_at")), last_tool=c.get("last_tool")))
        return out

    # ------------------------------------------------------------------ ContentApi

    async def put_file(self, owner: OwnerSession, *, server_path: str, data: bytes) -> str:
        d = await self._call(owner, "PUT", "/files", content=data,
                             params={"path": server_path})
        return str(d["sha256"])

    async def put_document(self, owner: OwnerSession, *, title: str, filename: str,
                           data: bytes) -> str:
        d = await self._call(owner, "POST", "/vault/documents", json={
            "title": title, "filename": filename,
            "data": base64.b64encode(data).decode("ascii")})
        return str(d["ref"])

    async def manifest(self, owner: OwnerSession) -> Mapping[str, str]:
        d = await self._call(owner, "GET", "/manifest")
        files = d.get("files") or {}
        return {str(k): str(v) for k, v in files.items()} if isinstance(files, dict) else {}

    async def backup_status(self, owner: OwnerSession) -> BackupStatus:
        d = await self._call(owner, "GET", "/backup/status")
        target = d.get("target")
        return BackupStatus(str(target) if target else None, _dt(d.get("verified_at")))

"""What the owner phase asks the owner's server (phase 5, ARCH §5.4, §13.3).

The vault, the owner's password hash, the TOTP secret and the passkeys live on the
server; the wizard only collects the owner's input and passes it on. ``OwnerSetupApi`` is
the port; ``HttpOwnerSetup`` speaks the setup API below, authenticated by the one-time
owner-setup token the provisioning step obtained (kept in memory, ``SetupTokenSource``).

Passkeys cannot be registered on ``127.0.0.1``: WebAuthn binds a passkey to the server's
host name (its RP ID). The server returns a one-time link to its own setup page; the
owner opens it (laptop) or picks "use a phone" in the browser's passkey dialog (phone).
An IP address cannot be an RP ID, so in Local mode the server's link is on
``http://localhost:<port>`` while the setup API is reached on ``127.0.0.1:<port>``; that
one alias (same scheme and port) is accepted, nothing else.

Wire API (server side is a shared change, see wizard/README.md), all JSON, bearer token:
``GET  /setup/api/status`` → ``OwnerStatus`` fields
``POST /setup/api/owner`` ``{password, vault_password?}`` → ``{recovery_phrase}``
``POST /setup/api/passkey-link`` ``{device}`` → ``{url}``
``POST /setup/api/totp`` → ``{secret, uri}``; ``POST /setup/api/totp/confirm`` ``{code}`` →
``{ok, recovery_codes}``
``POST /setup/api/statistics`` ``{enabled}`` → ``{}``
``POST /setup/api/backup`` ``{kind, settings, secrets}`` → ``{ok, message, restic_password}``
``POST /setup/api/recovery/rotate`` ``{password, vault_password?}`` → ``{recovery_phrase}``
``POST /setup/api/backup/password`` ``{password}`` → ``{restic_password}`` (shown again
for a new recovery kit; the owner password is re-checked)
``POST /setup/api/totp/recovery-codes`` ``{password}`` → ``{recovery_codes}`` (a new set;
the old codes stop working)
Errors: 4xx ``{"error": "<plain reason>"}``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

BackupTarget = Literal["s3", "b2", "r2", "sftp", "none"]
PasskeyDevice = Literal["laptop", "phone"]


class OwnerSetupError(Exception):
    """The server refused; ``str(e)`` is a plain reason for the wizard."""


@dataclass(frozen=True)
class OwnerStatus:
    owner_exists: bool = False
    password_kind: Literal["simple", "advanced"] | None = None
    passkeys: int = 0
    totp: bool = False
    statistics: bool | None = None
    backup: BackupTarget | None = None


@dataclass(frozen=True)
class RecoveryPhrase:
    words: SecretStr  # 24 words, space separated

    def split(self) -> list[str]:
        return self.words.get_secret_value().split()


@dataclass(frozen=True)
class TotpEnrollment:
    secret: SecretStr
    uri: SecretStr


@dataclass(frozen=True)
class TotpConfirmed:
    ok: bool
    recovery_codes: tuple[SecretStr, ...] = ()


@dataclass(frozen=True)
class BackupResult:
    ok: bool
    message: str | None = None
    restic_password: SecretStr | None = None


class OwnerSetupApi(Protocol):
    async def status(self) -> OwnerStatus: ...
    async def create_owner(self, password: SecretStr,
                           vault_password: SecretStr | None) -> RecoveryPhrase: ...
    async def passkey_link(self, device: PasskeyDevice) -> str: ...
    async def totp_begin(self) -> TotpEnrollment: ...
    async def totp_confirm(self, code: str) -> TotpConfirmed: ...
    async def set_statistics(self, enabled: bool) -> None: ...
    async def set_backup(self, kind: BackupTarget, settings: Mapping[str, str],
                         secrets: Mapping[str, SecretStr]) -> BackupResult: ...
    async def rotate_recovery(self, password: SecretStr,
                              vault_password: SecretStr | None = None) -> RecoveryPhrase: ...
    async def backup_password(self, password: SecretStr) -> SecretStr: ...
    async def new_totp_codes(self, password: SecretStr) -> tuple[SecretStr, ...]: ...


TokenSource = Callable[[], Awaitable[SecretStr]]


def origin_of(url: str) -> str:
    u = urlsplit(url)
    if u.scheme not in ("https", "http") or not u.hostname:
        raise OwnerSetupError(f"not a server address: {url!r}")
    return f"{u.scheme}://{u.netloc}"


def passkey_origins(origin: str) -> frozenset[str]:
    """Origins a passkey link may use: the server's own, plus ``localhost`` for a
    ``127.0.0.1`` origin (same scheme and port), because an IP cannot be an RP ID."""
    u = urlsplit(origin)
    out = {origin}
    if u.hostname == "127.0.0.1":
        port = f":{u.port}" if u.port else ""
        out.add(f"{u.scheme}://localhost{port}")
    return frozenset(out)


class HttpOwnerSetup:
    """``OwnerSetupApi`` over HTTPS (cloud) or ``http://127.0.0.1`` (local mode)."""

    def __init__(self, server_url: str, token: TokenSource, *,
                 client: httpx.AsyncClient | None = None, timeout: float = 60.0) -> None:
        self.origin = origin_of(server_url)
        if self.origin.startswith("http://") and urlsplit(self.origin).hostname not in (
                "127.0.0.1", "localhost"):
            raise OwnerSetupError("the setup API needs https except on this computer")
        self._token_source = token
        self._token: SecretStr | None = None
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    async def _call(self, method: str, path: str, body: Mapping[str, Any] | None = None,
                    *, retried: bool = False) -> dict[str, Any]:
        if self._token is None:
            self._token = await self._token_source()
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}"}
        try:
            r = await self._client.request(method, f"{self.origin}{path}", json=body,
                                           headers=headers)
        except httpx.HTTPError as e:
            raise OwnerSetupError(f"your server did not answer ({type(e).__name__}); "
                                  "check that it is running and press Retry") from None
        if r.status_code == 401 and not retried:
            self._token = None  # expired: fetch a new one once
            return await self._call(method, path, body, retried=True)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        if r.status_code >= 400 or not isinstance(data, dict):
            reason = data.get("error") if isinstance(data, dict) else None
            raise OwnerSetupError(str(reason or f"server refused (HTTP {r.status_code})"))
        return data

    async def status(self) -> OwnerStatus:
        d = await self._call("GET", "/setup/api/status")
        return OwnerStatus(owner_exists=bool(d.get("owner_exists")),
                           password_kind=d.get("password_kind"),
                           passkeys=int(d.get("passkeys") or 0), totp=bool(d.get("totp")),
                           statistics=d.get("statistics"), backup=d.get("backup"))

    async def create_owner(self, password: SecretStr,
                           vault_password: SecretStr | None) -> RecoveryPhrase:
        body: dict[str, Any] = {"password": password.get_secret_value()}
        if vault_password is not None:
            body["vault_password"] = vault_password.get_secret_value()
        d = await self._call("POST", "/setup/api/owner", body)
        return _phrase(d)

    async def passkey_link(self, device: PasskeyDevice) -> str:
        d = await self._call("POST", "/setup/api/passkey-link", {"device": device})
        url = str(d.get("url") or "")
        if not url or origin_of(url) not in passkey_origins(self.origin):
            raise OwnerSetupError("the server sent a passkey link for another address")
        return url

    async def totp_begin(self) -> TotpEnrollment:
        d = await self._call("POST", "/setup/api/totp", {})
        return TotpEnrollment(SecretStr(str(d["secret"])), SecretStr(str(d["uri"])))

    async def totp_confirm(self, code: str) -> TotpConfirmed:
        d = await self._call("POST", "/setup/api/totp/confirm", {"code": code})
        return TotpConfirmed(bool(d.get("ok")),
                             tuple(SecretStr(str(c)) for c in d.get("recovery_codes") or ()))

    async def set_statistics(self, enabled: bool) -> None:
        await self._call("POST", "/setup/api/statistics", {"enabled": enabled})

    async def set_backup(self, kind: BackupTarget, settings: Mapping[str, str],
                         secrets: Mapping[str, SecretStr]) -> BackupResult:
        d = await self._call("POST", "/setup/api/backup", {
            "kind": kind, "settings": dict(settings),
            "secrets": {k: v.get_secret_value() for k, v in secrets.items()}})
        pw = d.get("restic_password")
        return BackupResult(bool(d.get("ok")), d.get("message"),
                            SecretStr(str(pw)) if pw else None)

    async def rotate_recovery(self, password: SecretStr,
                              vault_password: SecretStr | None = None) -> RecoveryPhrase:
        body = {"password": password.get_secret_value()}
        if vault_password is not None and vault_password.get_secret_value():
            body["vault_password"] = vault_password.get_secret_value()
        d = await self._call("POST", "/setup/api/recovery/rotate", body)
        return _phrase(d)

    async def backup_password(self, password: SecretStr) -> SecretStr:
        d = await self._call("POST", "/setup/api/backup/password",
                             {"password": password.get_secret_value()})
        pw = str(d.get("restic_password") or "")
        if not pw:
            raise OwnerSetupError("the server did not return the backup password")
        return SecretStr(pw)

    async def new_totp_codes(self, password: SecretStr) -> tuple[SecretStr, ...]:
        d = await self._call("POST", "/setup/api/totp/recovery-codes",
                             {"password": password.get_secret_value()})
        codes = tuple(SecretStr(str(c)) for c in d.get("recovery_codes") or ())
        if not codes:
            raise OwnerSetupError("the server did not return recovery codes")
        return codes


def _phrase(d: Mapping[str, Any]) -> RecoveryPhrase:
    words = str(d.get("recovery_phrase") or "").split()
    if len(words) != 24:
        raise OwnerSetupError("the server did not return a 24-word recovery phrase")
    return RecoveryPhrase(SecretStr(" ".join(words)))

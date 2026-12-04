"""The panel's client of the updater API (ADR 0076). The updater lives in its own
container on the core network; without ``SELFMCP_UPDATER_URL`` (Local mode, dev) the
update screen says the updater is not running."""

from __future__ import annotations

from typing import Any

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict


class UpdaterLinkSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_UPDATER_", extra="ignore",
                                      frozen=True)

    url: str = ""  # e.g. http://updater:8095
    token: str = ""


class UpdaterUnavailable(RuntimeError):
    pass


class UpdaterClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.transport = transport

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None,
                    ) -> tuple[int, Any]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport,
                                         follow_redirects=False) as c:
                r = await c.request(method, f"{self.base}{path}", json=body, headers={
                    "Authorization": f"Bearer {self.token}"})
        except httpx.HTTPError as exc:
            raise UpdaterUnavailable(f"updater unreachable: {type(exc).__name__}") from exc
        if r.status_code == 401:
            raise UpdaterUnavailable("the updater refused the panel's token")
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    async def state(self) -> dict[str, Any] | None:
        code, body = await self._call("GET", "/v1/state")
        if code == 409:  # not initialised yet
            return None
        if code != 200 or not isinstance(body, dict):
            raise UpdaterUnavailable(f"updater answered {code}")
        return body

    async def hold(self, held: bool) -> bool:
        code, _ = await self._call("POST", "/v1/hold", {"held": held})
        return code == 200

    async def check(self) -> bool:
        code, _ = await self._call("POST", "/v1/check")
        return code == 202

    async def apply_now(self) -> bool:
        code, _ = await self._call("POST", "/v1/apply-now")
        return code == 202


def from_settings(s: UpdaterLinkSettings | None = None) -> UpdaterClient | None:
    s = s or UpdaterLinkSettings()
    if not s.url or not s.token:
        return None
    return UpdaterClient(s.url, s.token)

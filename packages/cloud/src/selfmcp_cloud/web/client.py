"""The web side's only way to the host: the provisioner's token API."""

from __future__ import annotations

from typing import Any, Protocol

import httpx


class ProvisionerError(RuntimeError):
    pass


class Provisioner(Protocol):
    async def call(self, path: str, body: dict[str, Any] | None = None, *,
                   wait_s: float = 30) -> dict[str, Any]: ...


class HttpProvisioner:
    def __init__(self, url: str, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self.url = url.rstrip("/")
        self.token = token
        self.transport = transport

    async def call(self, path: str, body: dict[str, Any] | None = None, *,
                   wait_s: float = 30) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            async with httpx.AsyncClient(timeout=wait_s, transport=self.transport) as c:
                if body is None:
                    r = await c.get(self.url + path, headers=headers)
                else:
                    r = await c.post(self.url + path, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ProvisionerError(f"the provisioner is not reachable ({type(exc).__name__})"
                                   ) from exc
        try:
            data = r.json()
        except ValueError:
            data = {"error": r.text[:200]}
        if r.status_code >= 400:
            raise ProvisionerError(str(data.get("error") or f"HTTP {r.status_code}"))
        return data if isinstance(data, dict) else {"data": data}

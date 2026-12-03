"""Playwright helpers for the M3 approval tests (ADR 0040): a Chromium page with a WebAuthn
virtual authenticator, which is how tests play "the human touched the sensor".

Browsers are not vendored: ``make playwright-install``. Without one, tests marked
``browser`` skip; ``SELFMCP_REQUIRE_BROWSER=1`` (CI) turns the skip into a failure.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

GET_ASSERTION_JS = """async (options) => {
  const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(options);
  return (await navigator.credentials.get({publicKey})).toJSON();
}"""
CREATE_CREDENTIAL_JS = """async (options) => {
  const publicKey = PublicKeyCredential.parseCreationOptionsFromJSON(options);
  return (await navigator.credentials.create({publicKey})).toJSON();
}"""


def _missing(reason: str) -> None:
    if os.environ.get("SELFMCP_REQUIRE_BROWSER") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


async def require_browser() -> None:
    """Skip (or fail under ``SELFMCP_REQUIRE_BROWSER=1``) when Chromium is not installed."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        _missing("playwright is not installed")
    try:
        async with async_playwright() as p:
            found = Path(p.chromium.executable_path).exists()  # noqa: ASYNC240
    except Exception as e:  # the driver cannot start on this platform
        _missing(f"playwright cannot start: {type(e).__name__}")
    if not found:
        _missing("Chromium for Playwright is missing (make playwright-install)")


@dataclass
class VirtualAuthenticator:
    """One platform passkey inside the page's browser context."""

    page: Any  # playwright.async_api.Page
    cdp: Any
    authenticator_id: str

    async def set_user_verified(self, verified: bool) -> None:
        """False = the sensor was touched but the user was not verified."""
        await self.cdp.send("WebAuthn.setUserVerified", {
            "authenticatorId": self.authenticator_id, "isUserVerified": verified})

    async def set_presence(self, automatic: bool) -> None:
        """False = nobody touches the sensor: ``credentials.get`` never resolves."""
        await self.cdp.send("WebAuthn.setAutomaticPresenceSimulation", {
            "authenticatorId": self.authenticator_id, "enabled": automatic})

    async def credentials(self) -> list[dict[str, Any]]:
        got = await self.cdp.send("WebAuthn.getCredentials",
                                  {"authenticatorId": self.authenticator_id})
        return list(got["credentials"])

    async def create(self, options: dict[str, Any]) -> dict[str, Any]:
        return dict(await self.page.evaluate(CREATE_CREDENTIAL_JS, options))

    async def get(self, options: dict[str, Any]) -> dict[str, Any]:
        return dict(await self.page.evaluate(GET_ASSERTION_JS, options))


@asynccontextmanager
async def passkey_page(url: str, *, html: str | None = None,
                       ignore_https_errors: bool = True) -> AsyncIterator[VirtualAuthenticator]:
    """Open ``url`` in headless Chromium with a virtual authenticator attached.

    With ``html`` the page is served from memory (no server needed): ``http://localhost``
    is a secure context, so WebAuthn works there.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            ctx = await browser.new_context(ignore_https_errors=ignore_https_errors)
            page = await ctx.new_page()
            if html is not None:
                await page.route(url, lambda route: route.fulfill(
                    status=200, content_type="text/html", body=html))
            cdp = await ctx.new_cdp_session(page)
            await cdp.send("WebAuthn.enable")
            added = await cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
                "protocol": "ctap2", "transport": "internal", "hasResidentKey": True,
                "hasUserVerification": True, "isUserVerified": True,
                "automaticPresenceSimulation": True}})
            await page.goto(url)
            yield VirtualAuthenticator(page, cdp, added["authenticatorId"])
        finally:
            await browser.close()

"""CIMD fetcher SSRF guard (ARCH §5.1, S13; PLAN WS2 acceptance)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from selfmcp_server.auth.cimd import CimdError, CimdFetcher

from .conftest import TEST_IP, FakeWeb, config

URL = "https://client.example/oauth/metadata.json"
DOC = {"client_id": URL, "client_name": "Example", "redirect_uris": ["http://127.0.0.1/cb"]}


def fetcher(web: FakeWeb, *, strict: bool = True, **cfg) -> CimdFetcher:
    return web.fetcher(config(**cfg), strict=strict)


async def test_fetch_pins_resolved_ip_and_keeps_name_for_tls():
    web = FakeWeb()
    web.serve(URL, DOC, ip="1.1.1.1")
    doc = await fetcher(web).fetch(URL)
    assert doc["client_name"] == "Example"
    (req,) = web.requests
    assert req.url.host == "1.1.1.1"                       # connects to the pinned address
    assert req.headers["host"] == "client.example"         # virtual host kept
    assert req.extensions["sni_hostname"] == "client.example"  # TLS verifies the name


@pytest.mark.parametrize("ip", ["10.0.0.1", "::ffff:127.0.0.1", "127.0.0.1", "169.254.169.254",
                                "100.64.0.1", "fd12::1", "0.0.0.0", "172.17.0.2"])
async def test_private_targets_rejected(ip):
    web = FakeWeb()
    web.serve(URL, DOC, ip=ip)
    with pytest.raises(CimdError, match="non-public"):
        await fetcher(web).fetch(URL)
    assert web.requests == []  # never connected


async def test_one_bad_address_poisons_the_answer():
    web = FakeWeb()
    web.serve(URL, DOC)
    web.dns["client.example"] = ["1.1.1.1", "10.0.0.1"]
    with pytest.raises(CimdError):
        await fetcher(web).fetch(URL)


@pytest.mark.parametrize("url", [
    "https://10.0.0.1/meta.json", "https://[::ffff:127.0.0.1]/meta.json",
    "https://vaultd/meta.json", "https://vaultd.internal/meta.json", "https://db/meta.json",
    "https://localhost/meta.json", "https://printer.local/meta.json",
    "http://client.example/meta.json", "https://client.example/", "https://client.example",
    "https://user:pw@client.example/meta.json", "https://client.example/meta.json#x",
    "not a url"])
async def test_bad_urls_rejected(url):
    web = FakeWeb()
    with pytest.raises(CimdError):
        await fetcher(web).fetch(url)
    assert web.requests == []


async def test_redirect_not_followed():
    web = FakeWeb()
    web.serve(URL, httpx.Response(302, headers={"Location": "https://10.0.0.1/x"}))
    with pytest.raises(CimdError, match="HTTP 302"):
        await fetcher(web, strict=False).fetch(URL)
    assert len(web.requests) == 1


async def test_size_cap():
    web = FakeWeb()
    web.serve(URL, httpx.Response(200, content=b"{" + b" " * 70000 + b"}"))
    with pytest.raises(CimdError, match="too large"):
        await fetcher(web, strict=False).fetch(URL)


async def test_timeout():
    async def slow(host: str, port: int) -> list[str]:
        await asyncio.sleep(5)
        return [TEST_IP]

    f = CimdFetcher(config(cimd_timeout_s=0.05), resolver=slow)
    with pytest.raises(CimdError, match="timed out"):
        await f.fetch(URL)


@pytest.mark.parametrize("doc", [
    {**DOC, "client_id": "https://other.example/meta.json"},
    {**DOC, "redirect_uris": []},
    {**DOC, "redirect_uris": ["http://evil.example/cb"]},
    {**DOC, "token_endpoint_auth_method": "client_secret_basic"},
    {**DOC, "client_name": "x" * 500},
    ["not", "an", "object"]])
async def test_document_validation(doc):
    web = FakeWeb()
    web.serve(URL, doc)
    with pytest.raises(CimdError):
        await fetcher(web, strict=False).fetch(URL)


async def test_non_json_and_errors():
    web = FakeWeb()
    web.serve(URL, httpx.Response(200, content=b"<html>"))
    with pytest.raises(CimdError, match="not JSON"):
        await fetcher(web, strict=False).fetch(URL)
    with pytest.raises(CimdError, match="resolve"):
        await fetcher(FakeWeb(), strict=False).fetch("https://nowhere.example/meta.json")

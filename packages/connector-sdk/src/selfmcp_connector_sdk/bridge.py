"""Talk to the bridge in the same container (ARCH §4.9): events and secret updates.

The bridge listens on loopback for the connector and on a Unix socket for the app. It
is untrusted from core's point of view, so these checks are a convenience only.
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from collections.abc import Mapping
from typing import Any

DEFAULT_URL = "http://127.0.0.1:8081"
EVENT_MAX_BYTES = 16 * 1024
TIMEOUT_S = 5.0


class BridgeError(Exception):
    pass


# The bridge is on loopback in the same container. Runners with egress get HTTP(S)_PROXY
# and an empty NO_PROXY (nothing may bypass the egress proxy), so the default opener would
# send this request to the proxy, which refuses loopback (ADR 0032). Never use a proxy here.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _url(path: str) -> str:
    return os.environ.get("SELFMCP_BRIDGE_URL", DEFAULT_URL).rstrip("/") + path


def _post(path: str, body: Mapping[str, Any]) -> None:
    data = json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(_url(path), data=data, method="POST",  # noqa: S310
                                 headers={"Content-Type": "application/json"})
    token = os.environ.get("SELFMCP_BRIDGE_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as resp:
            if resp.status >= 300:
                raise BridgeError(f"bridge answered {resp.status}")
    except OSError as exc:  # URLError, HTTPError, timeouts
        raise BridgeError(str(exc)) from None


def encode_event(type: str, data: Mapping[str, Any]) -> dict[str, Any]:
    if not type or type.startswith("__"):
        raise ValueError("event type is empty or reserved")
    body = {"type": type, "data": dict(data)}
    if len(json.dumps(body["data"], separators=(",", ":")).encode()) > EVENT_MAX_BYTES:
        raise ValueError("event data larger than 16 KB")
    return body


def emit(type: str, data: Mapping[str, Any]) -> None:
    """Emit a declared event (service connectors only)."""
    _post("/emit", encode_event(type, data))


async def aemit(type: str, data: Mapping[str, Any]) -> None:
    body = encode_event(type, data)
    await asyncio.to_thread(_post, "/emit", body)


def secret_update(slot: str, value: str) -> None:
    """Replace the value of a declared output slot (e.g. a refreshed token)."""
    if not slot or slot.startswith("__"):
        raise ValueError("slot name is empty or reserved")
    _post("/secret_update", {"slot": slot, "value": value})

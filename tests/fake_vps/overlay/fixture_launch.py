"""Serve the WS4 remote fixture on the fake VPS's compose network (test-only).

The fixture's own ``main()`` keeps the SDK's loopback-only Host allow-list, so a request
for ``remote-fixture:9100`` gets 421. This launcher allows exactly that Host header.
"""

from __future__ import annotations

import sys
from pathlib import Path

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings

sys.path.insert(0, str(Path(__file__).resolve().parent))

import remote_fixture  # copied next to this file by the provisioner overlay

HOST, PORT = "remote-fixture", 9100

if __name__ == "__main__":
    security = TransportSecuritySettings(allowed_hosts=[f"{HOST}:{PORT}"], allowed_origins=[])
    app = remote_fixture.build_server().streamable_http_app(transport_security=security)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")

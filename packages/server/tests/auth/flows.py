"""Client shapes for replayed OAuth flows.

Synthetic stand-ins shaped after each client's documented behaviour (ARCH F8–F10).
WS-V item 4 records the real flows; drop those recordings here and extend FLOWS.
All hosts besides the public product hosts used for the verified badge are reserved
example names.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CLAUDE_WEB_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@dataclass(frozen=True)
class Flow:
    name: str
    kind: str                         # cimd | dcr
    redirect_uri: str                 # the one used in the authorize request
    doc: dict[str, Any] = field(default_factory=dict)  # CIMD document or DCR body
    family: str = "other"
    verified: bool = False
    default_mode: str = "compact"
    secret: bool = False              # DCR with client_secret_post


FLOWS = [
    Flow("claude-code-cimd-loopback", "cimd", "http://localhost:53789/callback",
         {"client_id": "https://claude.ai/oauth/claude-code-client-metadata",
          "client_name": "Claude Code", "redirect_uris": ["http://localhost/callback"],
          "grant_types": ["authorization_code", "refresh_token"],
          "token_endpoint_auth_method": "none"},
         family="claude-code", verified=True, default_mode="full"),
    Flow("claude-web-dcr", "dcr", CLAUDE_WEB_CALLBACK,
         {"client_name": "Claude", "redirect_uris": [CLAUDE_WEB_CALLBACK],
          "grant_types": ["authorization_code", "refresh_token"],
          "token_endpoint_auth_method": "client_secret_post"},
         family="claude-web", verified=True, secret=True),
    Flow("claude-web-cimd", "cimd", CLAUDE_WEB_CALLBACK,
         {"client_id": "https://claude.ai/oauth/mcp-oauth-client-metadata",
          "client_name": "Claude", "redirect_uris": [CLAUDE_WEB_CALLBACK],
          "token_endpoint_auth_method": "none"},
         family="claude-web", verified=True),
    Flow("codex-dcr-loopback", "dcr", "http://127.0.0.1:41234/callback",
         {"client_name": "Codex", "redirect_uris": ["http://127.0.0.1/callback"],
          "token_endpoint_auth_method": "none"},
         family="codex"),
    Flow("unknown-dcr-https", "dcr", "https://app.example/oauth/cb",
         {"client_name": "Some app", "redirect_uris": ["https://app.example/oauth/cb"]}),
]

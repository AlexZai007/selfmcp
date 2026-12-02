"""Client family and default mode detection (ARCH §3.6).

First match wins: per-connection override -> OAuth client (Claude Code CIMD -> full,
claude.ai redirect -> compact) -> ``clientInfo.name`` table -> ``other``/``compact``.

Detection is a UX hint only (ADR 0004): it picks the instruction budget and the mode
*preset* offered at token issue. It never changes who the caller is or what it may do;
the mode of an issued credential is fixed in its ``Principal``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from selfmcp_core.contracts import ClientFamily, Mode, Principal

# clientInfo.name patterns (verify list in WS-V item 2; keep lowercase regexes).
CLIENT_INFO_TABLE: tuple[tuple[str, ClientFamily], ...] = (
    (r"^claude[- ]?code\b", "claude-code"),
    (r"^claude-ai$|^claude\.ai$|^anthropic/claude|^claude$|claude[- ]?desktop|claude[- ]?web",
     "claude-web"),
    (r"^codex|openai[- ]?codex", "codex"),
)
CLAUDE_WEB_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
_CLAUDE_CODE_CIMD = re.compile(r"^https://([a-z0-9-]+\.)*claude\.(ai|com)/.*claude[-_]?code",
                               re.I)
_CLAUDE_WEB_CIMD = re.compile(r"^https://([a-z0-9-]+\.)*claude\.ai/", re.I)
_CODEX_CIMD = re.compile(r"^https://([a-z0-9-]+\.)*(openai|chatgpt)\.com/.*codex", re.I)

DEFAULT_MODE: dict[ClientFamily, Mode] = {"claude-code": "full", "claude-web": "compact",
                                          "codex": "compact", "other": "compact"}


@dataclass(frozen=True)
class Detection:
    family: ClientFamily
    mode: Mode
    source: Literal["override", "oauth_client", "client_info", "default"]


def family_from_client_info(name: str | None) -> ClientFamily | None:
    if not name:
        return None
    n = name.strip().lower()
    for pattern, fam in CLIENT_INFO_TABLE:
        if re.search(pattern, n):
            return fam
    return None


def family_from_oauth(client_id: str | None, redirect_uri: str | None = None
                      ) -> ClientFamily | None:
    if redirect_uri and redirect_uri.rstrip("/") == CLAUDE_WEB_REDIRECT:
        return "claude-web"
    if client_id:
        if _CLAUDE_CODE_CIMD.match(client_id):
            return "claude-code"
        if _CODEX_CIMD.match(client_id):
            return "codex"
        if _CLAUDE_WEB_CIMD.match(client_id):
            return "claude-web"
    return None


def detect(*, override: Mode | None = None, oauth_client_id: str | None = None,
           redirect_uri: str | None = None, client_info_name: str | None = None) -> Detection:
    fam = family_from_oauth(oauth_client_id, redirect_uri)
    if override is not None:
        return Detection(fam or family_from_client_info(client_info_name) or "other",
                         override, "override")
    if fam is not None:
        return Detection(fam, DEFAULT_MODE[fam], "oauth_client")
    fam = family_from_client_info(client_info_name)
    if fam is not None:
        return Detection(fam, DEFAULT_MODE[fam], "client_info")
    return Detection("other", "compact", "default")


def effective_family(principal: Principal, client_info_name: str | None) -> ClientFamily:
    """Family for instruction budgets: the credential's, else what ``clientInfo`` says."""
    if principal.client_family != "other":
        return principal.client_family
    return family_from_client_info(client_info_name) or "other"

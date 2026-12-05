"""Device facts from the scan (ARCH §5.5): names only, never secrets or free text.

``os`` from the install, ``apps`` from which clients and Obsidian the scan saw,
``local_mcps`` from the migration (local-only entries that stay in the clients), ``shell``
when the caller knows it. Every value passes ``safe_fact_value`` and the closed lists
here; anything else is dropped before it leaves the computer (the server checks again).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from selfmcp_core.contracts.devices import safe_fact_value
from selfmcp_installer.contracts.findings import Finding
from selfmcp_installer.contracts.types import ClientId, OsName

CLIENT_APPS: Mapping[ClientId, str] = {
    "claude_code": "claude-code", "claude_desktop": "claude-desktop", "cursor": "cursor",
    "codex": "codex", "opencode": "opencode"}
SHELLS = frozenset({"bash", "zsh", "fish", "sh", "git-bash", "powershell", "pwsh", "cmd"})
_CLAUDE_CODE_KINDS = frozenset({"claude_md", "claude_agent", "claude_command",
                                "claude_memory"})


def apps_from_findings(findings: Iterable[Finding]) -> list[str]:
    apps: set[str] = set()
    for f in findings:
        if f.kind in ("obsidian_registry", "obsidian_vault"):
            apps.add("obsidian")
        elif f.kind in _CLAUDE_CODE_KINDS:
            apps.add("claude-code")
        elif f.kind == "codex_agents_md":
            apps.add("codex")
        c = f.client
        if c is not None and f.kind in ("mcp_entry", "client_env"):
            apps.add(CLIENT_APPS[c])
    return sorted(apps)


def collect_facts(os_name: OsName, findings: Iterable[Finding],
                  local_mcps: Sequence[str] = (), *, shell: str | None = None,
                  os_version: str | None = None) -> dict[str, str | list[str]]:
    out: dict[str, str | list[str]] = {"os": os_name}
    if os_version and safe_fact_value(os_version):
        out["os_version"] = os_version
    apps = [a for a in apps_from_findings(findings) if safe_fact_value(a)]
    if apps:
        out["apps"] = apps
    mcps = sorted({m for m in local_mcps if safe_fact_value(m)})
    if mcps:
        out["local_mcps"] = mcps
    if shell in SHELLS:
        out["shell"] = shell
    return out

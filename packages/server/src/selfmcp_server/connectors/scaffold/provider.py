"""``ScaffoldProvider``: builtin ``connectors_scaffold|write_file|test|install`` tools
(definitions are data in ``contracts.scaffold.SCAFFOLD_TOOLS``; ADR 0050 #11, ADR 0057).

Effects come from the definitions: three ``write`` tools and ``connectors_install`` as
``send``, so the gateway turns every install into an outbox draft, and while the session is
tainted it drafts scaffold writes too (``gateway.taint``, ``scaffold_effect``). This
provider never sees a call the owner has not let through. Owner principals only.
"""

from __future__ import annotations

from typing import Any, Literal

from selfmcp_core.contracts import CallContext, ToolDef, ToolResult
from selfmcp_core.contracts.scaffold import SCAFFOLD_TOOLS, ScaffoldLanguage, ScaffoldRefused
from selfmcp_core.contracts.tools import ToolsChangedCallback
from selfmcp_server.connectors.scaffold.service import ScaffoldManager

NAMESPACE = "connectors"
PROVIDER_ID = "builtin_connectors_scaffold"
HINTS = {
    "bad_name": "Use 2-32 chars: lowercase letters, digits and '-', starting with a letter.",
    "forbidden_file": "Dockerfiles, .npmrc, setup.py and similar files are not allowed.",
    "install_script": "Remove npm lifecycle scripts that run at install time.",
    "not_found": "Call connectors_scaffold first.",
}


def _error(code: str, detail: str = "") -> ToolResult:
    msg = f"Error ({code})" + (f": {detail}" if detail else "")
    if code in HINTS:
        msg += f" {HINTS[code]}"
    return ToolResult.text(msg, structured={"error": code, "detail": detail}, is_error=True)


def _str(a: dict[str, Any], key: str) -> str:
    v = a.get(key)
    if not isinstance(v, str):
        raise ScaffoldRefused("invalid_argument", f"'{key}' must be a string")
    return v


class ScaffoldProvider:
    id: str = PROVIDER_ID
    namespace: str = NAMESPACE
    kind: Literal["builtin", "remote", "runner"] = "builtin"

    def __init__(self, service: ScaffoldManager) -> None:
        self.service = service

    async def list_tools(self) -> list[ToolDef]:
        return list(SCAFFOLD_TOOLS)

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        return None  # static tool set

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        if not ctx.principal.is_owner:
            return _error("forbidden", "only the owner's connections can write connectors")
        handler = {"connectors_scaffold": self._scaffold,
                   "connectors_write_file": self._write,
                   "connectors_test": self._test,
                   "connectors_install": self._install}.get(name)
        if handler is None:
            return _error("unknown_tool", name[:60])
        if not isinstance(args, dict):
            return _error("invalid_argument", "arguments must be an object")
        try:
            return await handler(args, ctx)
        except ScaffoldRefused as e:
            return _error(e.code, e.detail[:300])

    async def _scaffold(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        raw = _str(a, "language")
        langs: dict[str, ScaffoldLanguage] = {"python": "python", "node": "node"}
        if raw not in langs:
            raise ScaffoldRefused("bad_language", raw[:20])
        p = await self.service.scaffold(_str(a, "name"), langs[raw], _str(a, "purpose"),
                                        principal_id=ctx.principal_id,
                                        connection_id=str(ctx.principal.connection_id))
        files = sorted(self.service._files(p.name).files())
        return ToolResult.text(
            f"Created connector project {p.name} ({p.language}) from the template. Files: "
            f"{', '.join(files[:40])}. Edit with connectors_write_file, then run "
            "connectors_test.",
            structured={"name": p.name, "language": p.language, "commit": p.head_sha,
                        "files": files})

    async def _write(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        r = await self.service.write_file(_str(a, "name"), _str(a, "path"), _str(a, "content"),
                                          principal_id=ctx.principal_id)
        return ToolResult.text(f"Wrote {r.path} ({r.bytes} bytes) in {r.name}; commit "
                               f"{r.sha[:12]}.",
                               structured={"name": r.name, "path": r.path, "commit": r.sha,
                                           "bytes": r.bytes})

    async def _test(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        r = await self.service.test(_str(a, "name"), connection_id=str(
            ctx.principal.connection_id))
        head = {"passed": "Tests passed.", "failed": "Tests failed.",
                "timeout": "Tests timed out (120 s).", "error": "The test run failed.",
                "quota": "Test quota reached."}[r.status]
        return ToolResult.text(f"{head} Runs left this hour: {r.runs_left_this_hour}.\n"
                               f"{r.log}",
                               structured={"name": r.name, "status": r.status,
                                           "duration_ms": r.duration_ms,
                                           "runs_left_this_hour": r.runs_left_this_hour,
                                           "log": r.log},
                               is_error=r.status in ("error", "quota"))

    async def _install(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        rid = await self.service.install(_str(a, "name"), principal_id=ctx.principal_id,
                                         connection_id=str(ctx.principal.connection_id))
        return ToolResult.text(
            f"NOT INSTALLED YET. The owner reviews the full diff, manifest, effects and "
            f"network access (review {rid}) and approves it in the panel Inbox.",
            structured={"status": "pending_review", "review_id": rid})

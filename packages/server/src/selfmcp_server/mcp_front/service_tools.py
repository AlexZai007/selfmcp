"""The seven service tools, exactly as ARCH §3.3. Names never change (REQ 3).

Only the ``search_tools`` description varies: it ends with the live capability map.
"""

from __future__ import annotations

import copy
from typing import Any

SERVICE_TOOL_NAMES = ("overview", "search_tools", "get_tool", "call_tool", "connect", "status",
                      "get_skill")
ALWAYS_LOAD = {"anthropic/alwaysLoad": True}

_DEFS: dict[str, dict[str, Any]] = {
    "overview": {
        "description": (
            "SelfMCP (owner's hub): call once at the start of any conversation about the "
            "owner's life, work, files, messages or accounts. Returns who you are talking to "
            "and on which device, the owner's profile summary, connected services and what "
            "they can do, skills, vault state and drafts awaiting confirmation."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    "search_tools": {
        "description": (
            "SelfMCP (owner's hub): find tools across all connected services. ALWAYS call "
            "before saying you cannot do something. Any language. Connected: {map}"),
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "minLength": 2},
            "upstream": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8}},
            "required": ["query"]},
    },
    "get_tool": {
        "description": ("SelfMCP: full input schema of a tool from search_tools (only needed "
                        "for large schemas)."),
        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                        "required": ["name"]},
    },
    "call_tool": {
        "description": (
            "SelfMCP: call any tool found via search_tools. Secrets: pass "
            "{\"$secret\":\"<vault item>/<field>\"} only in fields marked secret. Tools marked "
            "needs_confirmation create a DRAFT, they do not send."),
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string"}, "arguments": {}}, "required": ["name"]},
    },
    "connect": {
        "description": (
            "SelfMCP: add an MCP or manage one. To move an MCP from a client config, pass its "
            "WHOLE entry as service in one call, read straight from the config (JSON with url "
            "+ headers, or command + args + env; `claude mcp add ...`; `KEY=v npx pkg`): "
            "secrets go to the vault, never ask the owner to copy them. If the entry points "
            "at files on this computer (a config path in args or env, e.g. --config "
            "~/x/accounts.json), READ each file locally and pass it in the same call as "
            "files=[{path: <path as written in the entry>, content: <file text>}]; files "
            "with secrets go to the vault. Manage by name with action remove / restart / "
            "update / set_network / set_secret / configure (args, env, secret_env, files, "
            "remove_env, remove_files) / copy (another copy with its own name, e.g. one per "
            "account, plus that copy's own env/files) / clear_data (empty the MCP's data "
            "folder). Depending on the owner's settings it happens at once or returns a "
            "link to approve."),
        "inputSchema": {"type": "object", "properties": {
            "service": {"type": "string", "description": "the entry, or the MCP's name"},
            "reason": {"type": "string", "maxLength": 200},
            "action": {"type": "string", "enum": ["connect", "remove", "restart", "update",
                                                  "set_network", "set_secret", "configure",
                                                  "copy", "clear_data"],
                       "default": "connect"},
            "files": {"type": "array", "maxItems": 8, "items": {
                "type": "object", "properties": {
                    "path": {"type": "string", "description": "as written in the entry, or "
                             "/config/<name> where the MCP will find it"},
                    "content": {"type": "string", "description": "the file text (<= 64 KB)"},
                    "secret": {"type": "boolean"}},
                "required": ["path", "content"]},
                "description": "connect/configure/copy: config files the MCP reads"},
            "args": {"type": "array", "items": {"type": "string"},
                     "description": "configure/copy: the MCP's arguments (replaces them)"},
            "env": {"description": "set_secret: variable name; configure/copy: object "
                    "NAME -> value (secret-looking values go to the vault)"},
            "secret_env": {"type": "object", "additionalProperties": {"type": "string"},
                           "description": "configure/copy: NAME -> value kept in the vault"},
            "remove_env": {"type": "array", "items": {"type": "string"}},
            "remove_files": {"type": "array", "items": {"type": "string"}},
            "name": {"type": "string", "description": "copy: the new copy's short name "
                     "(a-z, 0-9, _; up to 12)"},
            "egress": {"type": "string", "enum": ["none", "public", "allow"],
                       "description": "set_network: public = HTTPS to any public host"},
            "hosts": {"type": "array", "items": {"type": "string"},
                      "description": "set_network with egress allow"},
            "value": {"type": "string", "description": "set_secret: the secret value"}},
            "required": ["service"]},
    },
    "status": {
        "description": (
            "SelfMCP: health of connected services, vault lock state, drafts and long-running "
            "jobs. Pass draft_id or job_id to check one."),
        "inputSchema": {"type": "object", "properties": {
            "draft_id": {"type": "string"}, "job_id": {"type": "string"},
            "upstream": {"type": "string"}}},
    },
    "get_skill": {
        "description": ("SelfMCP: get the instructions of one of the owner's skills (list in "
                        "overview). Follow them."),
        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                        "required": ["name"]},
    },
}

# ``connect`` is not read-only since ADR 0096 (remove / restart / update)
READ_ONLY = {"overview", "search_tools", "get_tool", "status", "get_skill"}


def map_inline(capability_map: str, limit: int = 1000) -> str:
    text = "; ".join(ln.strip() for ln in capability_map.splitlines() if ln.strip())
    return text[:limit] if text else "nothing yet"


def service_tool_defs(capability_map: str) -> list[dict[str, Any]]:
    """MCP Tool dicts for the service tools, in fixed order."""
    out = []
    for name in SERVICE_TOOL_NAMES:
        d = copy.deepcopy(_DEFS[name])
        if name == "search_tools":
            d["description"] = d["description"].format(map=map_inline(capability_map))
        out.append({"name": name, **d, "annotations": {"readOnlyHint": name in READ_ONLY},
                    "_meta": dict(ALWAYS_LOAD)})
    return out


def input_schema(name: str) -> dict[str, Any]:
    return copy.deepcopy(_DEFS[name]["inputSchema"])

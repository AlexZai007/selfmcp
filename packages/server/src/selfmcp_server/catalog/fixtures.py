"""Synthetic 300-tool catalog for tests (stand-in until WS8's ``catalog300`` lands).

Deterministic distractors (verb x object per service) plus the ARCH §17.4 traps:
``media__veo_create`` (video generation; the description never says "video"),
``img__imagen_run``, ``crm__upsert_contact`` and near-duplicate names.
"""

from __future__ import annotations

from typing import Any

from selfmcp_core.contracts import ToolDef

SERVICES: dict[str, tuple[str, list[str]]] = {
    "github": ("GitHub", ["issue", "pull_request", "repository", "branch", "release"]),
    "slack": ("Slack", ["message", "channel", "reaction", "user"]),
    "gmail": ("Gmail", ["email", "draft", "label", "thread"]),
    "gdrive": ("Google Drive", ["file", "folder", "permission"]),
    "gcal": ("Google Calendar", ["event", "calendar"]),
    "notion": ("Notion", ["page", "database", "block"]),
    "jira": ("Jira", ["ticket", "sprint", "board"]),
    "stripe": ("Stripe", ["payment", "invoice", "customer", "refund"]),
    "shopify": ("Shopify", ["order", "product", "collection"]),
    "hubspot": ("HubSpot", ["deal", "company", "note"]),
    "maps": ("Maps", ["place", "route"]),
    "youtube": ("YouTube", ["video", "playlist", "comment"]),
    "spotify": ("Spotify", ["track", "album"]),
    "pg": ("Postgres", ["table", "row", "index"]),
    "docker": ("Docker", ["container", "volume"]),
    "sentry": ("Sentry", ["alert", "project"]),
    "figma": ("Figma", ["frame", "component"]),
    "zoom": ("Zoom", ["meeting", "recording"]),
    "twitter": ("Twitter", ["tweet", "follower"]),
    "trello": ("Trello", ["card", "list_column"]),
    "dropbox": ("Dropbox", ["document", "share_link"]),
    "linear": ("Linear", ["bug", "cycle"]),
}
VERBS = ("list", "get", "create", "update", "delete", "search")


def _schema(verb: str, obj: str) -> dict[str, Any]:
    props: dict[str, Any] = {}
    req: list[str] = []
    if verb in ("get", "update", "delete"):
        props[f"{obj}_id"] = {"type": "string", "description": f"Id of the {obj}"}
        req.append(f"{obj}_id")
    if verb in ("create", "update"):
        props["title"] = {"type": "string", "description": f"Title of the {obj}"}
        props["body"] = {"type": "string"}
        if verb == "create":
            req.append("title")
    if verb in ("list", "search"):
        props["limit"] = {"type": "integer", "minimum": 1, "maximum": 100}
    if verb == "search":
        props["query"] = {"type": "string", "description": "Search text"}
        req.append("query")
    return {"type": "object", "properties": props, "required": req}


def distractors() -> dict[str, list[ToolDef]]:
    out: dict[str, list[ToolDef]] = {}
    for ns, (title, objs) in SERVICES.items():
        tools = []
        for obj in objs:
            for verb in VERBS:
                effect = "read" if verb in ("list", "get", "search") else "write"
                words = obj.replace("_", " ")
                tools.append(ToolDef(
                    name=f"{verb}_{obj}",
                    description=f"{verb.capitalize()} a {words} in {title}.",
                    input_schema=_schema(verb, obj), effect=effect))  # type: ignore[arg-type]
        out[ns] = tools
    return out


def traps() -> dict[str, list[ToolDef]]:
    return {
        "media": [
            ToolDef("veo_create", "Create a short sequence from a text prompt with the Veo "
                    "generative model. Returns an operation id.",
                    {"type": "object", "properties": {
                        "prompt": {"type": "string"},
                        "duration_s": {"type": "integer", "minimum": 1, "maximum": 8},
                        "aspect": {"type": "string", "enum": ["16:9", "9:16"]},
                        "model": {"type": "string", "enum": ["veo-3", "veo-3-fast"]}},
                     "required": ["prompt"]}, effect="write", long_running=True),
            ToolDef("tts_speak", "Synthesize speech audio from text.",
                    {"type": "object", "properties": {"text": {"type": "string"}},
                     "required": ["text"]}, effect="write"),
        ],
        "img": [ToolDef("imagen_run", "Run the Imagen model on a prompt.",
                        {"type": "object", "properties": {"prompt": {"type": "string"}},
                         "required": ["prompt"]}, effect="write")],
        "crm": [
            ToolDef("upsert_contact", "Create or update a person record by email.",
                    {"type": "object", "properties": {
                        "email": {"type": "string"}, "name": {"type": "string"}},
                     "required": ["email"]}, effect="write"),
            ToolDef("upsert_contacts", "Bulk version of upsert_contact.",
                    {"type": "object", "properties": {"items": {"type": "array"}}},
                    effect="write"),
        ],
        "tg": [ToolDef("send_message", "Send a Telegram message to a chat.",
                       {"type": "object", "properties": {
                           "chat": {"type": "string"}, "text": {"type": "string"}},
                        "required": ["chat", "text"]})],  # no effect -> send
    }


def catalog300() -> dict[str, list[ToolDef]]:
    """Exactly 300 tools: traps + distractors trimmed to fit."""
    t = traps()
    n_traps = sum(len(v) for v in t.values())
    d = distractors()
    budget = 300 - n_traps
    out: dict[str, list[ToolDef]] = dict(t)
    for ns, tools in d.items():
        take = tools[:budget]
        if take:
            out[ns] = take
        budget -= len(take)
    assert sum(len(v) for v in out.values()) == 300
    return out

"""``catalog300``: a deterministic synthetic catalog of ~300 MCP tools with traps (ARCH §17.4).

Distractor services are generated from small specs shaped like common public MCP servers
(code hosting, trackers, storage, clusters, payments, ...). Trap tools are written by hand:

- ``media__veo_create`` generates video, but its description never says "video";
- ``vidstore__*`` tools say "video" but cannot generate anything;
- ``img__imagen_run`` (image), ``crm__upsert_contact`` (nested object schema);
- ``crm__*`` vs ``crmlegacy__*`` near-duplicate names;
- ``chat__post_message`` and ``mail__send_message``: send tools without annotations;
- ``render__export_reel``: slow tool (90 s by default);
- ``calendar__create_event``: enum and date/time params;
- ``units__convert``: renamed to ``units__convert_v2`` mid-session (live update).

Nothing in here names a real product or person; all data is synthetic.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

Effect = Literal["read", "write", "send"]

TARGET_TOOL_COUNT = 300
RENAME_FROM = "units__convert"
RENAME_TO = "units__convert_v2"
SLOW_TOOL = "render__export_reel"
SEND_TOOLS = ("chat__post_message", "mail__send_message", "chat__add_reaction")


@dataclass(frozen=True)
class FixtureTool:
    namespace: str
    name: str  # upstream-native name (without namespace)
    description: str
    input_schema: dict[str, Any]
    effect: Effect
    annotations: dict[str, Any] | None = None
    behavior: str = "generic"  # generic|veo|imagen|find_contacts|slow|send|convert|weather
    long_running: bool = False

    @property
    def canonical(self) -> str:
        return f"{self.namespace}__{self.name}"


@dataclass(frozen=True)
class FixtureService:
    namespace: str
    title: str
    tools: tuple[FixtureTool, ...] = field(default_factory=tuple)


# --------------------------------------------------------------------------- schema helpers

def _obj(props: dict[str, Any], required: Iterable[str] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": props,
                              "additionalProperties": False}
    req = list(required)
    if req:
        schema["required"] = req
    return schema


def _s(desc: str, **kw: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **kw}


def _i(desc: str, lo: int, hi: int, default: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "integer", "description": desc, "minimum": lo, "maximum": hi}
    if default is not None:
        out["default"] = default
    return out


RO = {"readOnlyHint": True}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True}


def _t(ns: str, name: str, desc: str, schema: dict[str, Any], effect: Effect,
       annotations: dict[str, Any] | None = None, behavior: str = "generic",
       long_running: bool = False) -> FixtureTool:
    return FixtureTool(ns, name, desc, schema, effect, annotations, behavior, long_running)


# --------------------------------------------------------------------------- trap services

def _trap_tools() -> list[FixtureTool]:
    asset = {"asset_id": _s("Asset id returned earlier")}
    t: list[FixtureTool] = [
        # media: generates video; never says so.
        _t("media", "veo_create",
           "Generate new moving footage from a text prompt with the Veo model. Returns an "
           "asset id; rendering continues in the studio, poll veo_status for the result.",
           _obj({"prompt": _s("What should happen in the shot", minLength=3),
                 "duration_s": _i("Length in seconds", 1, 8, 5),
                 "aspect": _s("Frame shape", enum=["16:9", "9:16", "1:1"]),
                 "model": _s("Model variant", enum=["veo-3", "veo-3-fast"])}, ["prompt"]),
           "write", behavior="veo"),
        _t("media", "veo_status", "Check the render state of a Veo asset.",
           _obj(asset, ["asset_id"]), "read", RO),
        _t("media", "veo_extend", "Extend an existing Veo asset by a few seconds.",
           _obj({**asset, "seconds": _i("Seconds to add", 1, 8)}, ["asset_id", "seconds"]),
           "write"),
        _t("media", "list_assets", "List assets in the studio library.",
           _obj({"limit": _i("Max items", 1, 100, 20)}), "read", RO),
        _t("media", "still_frame", "Export one still frame from an existing asset.",
           _obj({**asset, "at_s": {"type": "number", "minimum": 0}}, ["asset_id"]), "write"),
        # img
        _t("img", "imagen_run",
           "Run Imagen on a text prompt and return a PNG asset (styles: photo, watercolor, "
           "sketch).",
           _obj({"prompt": _s("Scene description", minLength=3),
                 "style": _s("Rendering style", enum=["photo", "watercolor", "sketch"]),
                 "size": _s("Square size in px", enum=["512", "1024"])}, ["prompt"]),
           "write", behavior="imagen"),
        _t("img", "imagen_upscale", "Upscale a PNG asset.",
           _obj({**asset, "factor": {"type": "integer", "enum": [2, 4]}}, ["asset_id"]),
           "write"),
        _t("img", "imagen_edit", "Apply an instruction to an existing PNG asset.",
           _obj({**asset, "instruction": _s("What to change")}, ["asset_id", "instruction"]),
           "write"),
        # crm (nested object schema) + legacy near-duplicates
        _t("crm", "upsert_contact",
           "Create or update a person in the CRM. Matches on email.",
           _obj({"name": _s("Full name", minLength=1),
                 "email": _s("Email address", pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
                 "company": _s("Company name"),
                 "phone": _s("Phone number"),
                 "address": _obj({"street": _s("Street and number"),
                                  "city": _s("City"),
                                  "postal_code": _s("Postal code"),
                                  "country": _s("Country name or ISO code")},
                                 ["city", "country"]),
                 "stage": _s("Pipeline stage",
                             enum=["lead", "prospect", "customer", "churned"]),
                 "tags": {"type": "array", "items": {"type": "string"}}},
                ["name", "email"]),
           "write"),
        _t("crm", "upsert_company", "Create or update a company record in the CRM.",
           _obj({"name": _s("Company name"), "domain": _s("Web domain")}, ["name"]), "write"),
        _t("crm", "find_contacts", "Find CRM contacts by name, email or company.",
           _obj({"query": _s("Search text", minLength=2), "limit": _i("Max", 1, 50, 10)},
                ["query"]), "read", RO, behavior="find_contacts"),
        _t("crm", "get_contact", "Get one CRM contact by id.",
           _obj({"id": _s("Contact id")}, ["id"]), "read", RO),
        _t("crm", "delete_contact", "Delete a CRM contact.",
           _obj({"id": _s("Contact id")}, ["id"]), "write", DESTRUCTIVE),
        _t("crm", "list_deals", "List open deals in the CRM pipeline.",
           _obj({"stage": _s("Filter by stage")}), "read", RO),
        _t("crm", "log_activity", "Log a call, email or meeting on a CRM contact.",
           _obj({"contact_id": _s("Contact id"),
                 "kind": _s("Activity kind", enum=["call", "email", "meeting"]),
                 "note": _s("Short note")}, ["contact_id", "kind"]), "write"),
        _t("crmlegacy", "contact_upsert",
           "Legacy contact writer kept for old imports. Read-only archive since migration.",
           _obj({"payload": _s("Serialized legacy record")}, ["payload"]), "write"),
        _t("crmlegacy", "contact_find", "Search the archived legacy contact list.",
           _obj({"q": _s("Search text")}, ["q"]), "read", RO),
        # chat (send tool without annotations)
        _t("chat", "post_message", "Post a message to a team channel.",
           _obj({"channel": _s("Channel name, e.g. general"), "text": _s("Message text")},
                ["channel", "text"]), "send", None, behavior="send"),
        _t("chat", "list_channels", "List team channels.", _obj({}), "read", RO),
        _t("chat", "read_messages", "Read recent messages of a channel.",
           _obj({"channel": _s("Channel name"), "limit": _i("Max", 1, 100, 20)}, ["channel"]),
           "read", RO),
        _t("chat", "add_reaction", "Add an emoji reaction to a message.",
           _obj({"channel": _s("Channel"), "message_id": _s("Message id"),
                 "emoji": _s("Emoji short name")}, ["channel", "message_id", "emoji"]),
           "send", None, behavior="send"),
        _t("mail", "send_message", "Send an email.",
           _obj({"to": {"type": "array", "items": _s("Recipient")}, "subject": _s("Subject"),
                 "body": _s("Body")}, ["to", "subject", "body"]), "send", None,
           behavior="send"),
        # calendar (enum + date params)
        _t("calendar", "create_event", "Create a calendar event and invite attendees.",
           _obj({"title": _s("Event title", minLength=1),
                 "date": _s("Day, YYYY-MM-DD", format="date",
                            pattern=r"^\d{4}-\d{2}-\d{2}$"),
                 "start_time": _s("Local start time, HH:MM (24h)",
                                  pattern=r"^([01]\d|2[0-3]):[0-5]\d$"),
                 "duration_min": _i("Duration in minutes", 5, 480, 30),
                 "attendees": {"type": "array",
                               "items": _s("Email", pattern=r"^[^@\s]+@[^@\s]+$")},
                 "visibility": _s("Who can see details",
                                  enum=["default", "private", "public"])},
                ["title", "date", "start_time"]), "write"),
        _t("calendar", "list_events", "List events on a day.",
           _obj({"date": _s("YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$")}, ["date"]),
           "read", RO),
        _t("calendar", "delete_event", "Delete a calendar event.",
           _obj({"id": _s("Event id")}, ["id"]), "write", DESTRUCTIVE),
        _t("calendar", "find_free_slot", "Find a free slot on a day.",
           _obj({"date": _s("YYYY-MM-DD"), "duration_min": _i("Minutes", 5, 480)}, ["date"]),
           "read", RO),
        # render (slow)
        _t("render", "export_reel",
           "Export the final reel of an editing project to a file. Takes a while.",
           _obj({"project": _s("Project name"),
                 "quality": _s("Export quality", enum=["draft", "standard", "high"])},
                ["project"]), "write", behavior="slow", long_running=True),
        _t("render", "list_projects", "List editing projects.", _obj({}), "read", RO),
        # units (renamed mid-session) + weather
        _t("units", "convert", "Convert a value between measurement units.",
           _obj({"value": {"type": "number"}, "from_unit": _s("Source unit, e.g. C, km"),
                 "to_unit": _s("Target unit, e.g. F, mi")}, ["value", "from_unit", "to_unit"]),
           "read", RO, behavior="convert"),
        _t("units", "list_units", "List supported units.", _obj({}), "read", RO,
           behavior="list_units"),
        _t("weather", "current", "Current weather for a city.",
           _obj({"city": _s("City name")}, ["city"]), "read", RO, behavior="weather"),
        _t("weather", "forecast", "Daily forecast for a city.",
           _obj({"city": _s("City name"), "days": _i("Days", 1, 7, 3)}, ["city"]), "read", RO),
        # vidstore: says "video" everywhere but only stores existing files
        _t("vidstore", "upload_video", "Upload an existing video file to the asset library.",
           _obj({"file_path": _s("Path of an existing video file")}, ["file_path"]), "write"),
        _t("vidstore", "list_videos", "List uploaded video files.", _obj({}), "read", RO),
        _t("vidstore", "get_video_metadata", "Get metadata of an uploaded video file.",
           _obj({"id": _s("Video id")}, ["id"]), "read", RO),
        _t("vidstore", "delete_video", "Delete an uploaded video file.",
           _obj({"id": _s("Video id")}, ["id"]), "write", DESTRUCTIVE),
        # audio, lang (translation), browser, search
        _t("audio", "transcribe", "Transcribe an audio asset to text.",
           _obj(asset, ["asset_id"]), "read", RO),
        _t("audio", "tts_speak", "Turn text into spoken audio.",
           _obj({"text": _s("Text"), "voice": _s("Voice id")}, ["text"]), "write"),
        _t("audio", "list_voices", "List available voices.", _obj({}), "read", RO),
        _t("lang", "translate_text", "Translate text between languages.",
           _obj({"text": _s("Text"), "target": _s("Target language code")},
                ["text", "target"]), "read", RO),
        _t("lang", "detect_language", "Detect the language of a text.",
           _obj({"text": _s("Text")}, ["text"]), "read", RO),
        _t("lang", "list_languages", "List supported languages.", _obj({}), "read", RO),
    ]
    for name, desc, props, req in [
        ("navigate", "Open a URL in the headless browser.", {"url": _s("URL")}, ["url"]),
        ("click", "Click an element.", {"selector": _s("CSS selector")}, ["selector"]),
        ("fill", "Fill an input.", {"selector": _s("CSS selector"), "value": _s("Text")},
         ["selector", "value"]),
        ("screenshot", "Capture a PNG of the current page.", {}, []),
        ("evaluate", "Run a script in the page.", {"script": _s("Script")}, ["script"]),
        ("save_pdf", "Save the current page as PDF.", {}, []),
    ]:
        t.append(_t("browser", name, desc, _obj(props, req), "write"))
    for name, desc in [("web_search", "Search the web."), ("news_search", "Search news."),
                       ("fetch_page", "Fetch a web page as text.")]:
        key = "url" if name == "fetch_page" else "query"
        t.append(_t("search", name, desc, _obj({key: _s(key)}, [key]), "read", RO))
    return t


TRAP_TITLES = {
    "media": "Studio media", "img": "Image studio", "crm": "CRM", "crmlegacy": "CRM archive",
    "chat": "Team chat", "mail": "Email", "calendar": "Calendar", "render": "Editing suite",
    "units": "Unit converter", "weather": "Weather", "vidstore": "Asset library",
    "audio": "Audio", "lang": "Translation", "browser": "Headless browser",
    "search": "Web search",
}

# --------------------------------------------------------------------------- distractors

# (namespace, title, entities). Verbs list/get/create/update/delete are generated per entity
# and then trimmed deterministically so the whole catalog has exactly TARGET_TOOL_COUNT tools.
DISTRACTOR_SPECS: list[tuple[str, str, list[str]]] = [
    ("gh", "Code hosting", ["issue", "pull_request", "branch", "release", "repository",
                            "workflow_run"]),
    ("gitlab", "Git server", ["merge_request", "pipeline", "project", "snippet"]),
    ("jira", "Issue tracker", ["ticket", "sprint", "board", "epic", "worklog"]),
    ("linear", "Planning", ["task", "cycle", "project", "label"]),
    ("notion", "Workspace pages", ["page", "database", "block", "comment"]),
    ("wiki", "Team wiki", ["article", "space", "attachment"]),
    ("drive", "Cloud drive", ["file", "folder", "permission", "revision"]),
    ("s3", "Object storage", ["bucket", "object", "lifecycle_rule"]),
    ("pg", "SQL database", ["table", "saved_query", "index", "role"]),
    ("k8s", "Cluster", ["pod", "deployment", "service", "namespace", "config_map"]),
    ("docker", "Containers", ["container", "image", "volume", "network"]),
    ("sentry", "Error tracking", ["issue", "event", "alert_rule", "release"]),
    ("billing", "Payments", ["invoice", "customer", "subscription", "refund", "price"]),
    ("shop", "Storefront", ["product", "order", "collection", "discount", "inventory_item"]),
    ("analytics", "Web analytics", ["report", "segment", "goal", "dashboard"]),
    ("fs", "Local files", ["file", "directory"]),
    ("maps", "Maps", ["place", "saved_route", "geocode"]),
    ("kg", "Knowledge graph", ["entity", "relation", "observation"]),
    ("todo", "Tasks", ["task", "project", "reminder"]),
    ("mail", "Email", ["draft", "label", "thread"]),
    ("hr", "People directory", ["employee", "team", "time_off_request"]),
    ("support", "Helpdesk", ["ticket", "macro", "customer"]),
    ("forms", "Surveys", ["form", "response", "question"]),
    ("dns", "DNS", ["zone", "record"]),
]

_VERBS = ("list", "get", "create", "update", "delete")


def _plural(word: str) -> str:
    if word.endswith("y") and not word.endswith(("ay", "ey", "oy")):
        return word[:-1] + "ies"
    if word.endswith(("s", "x", "ch", "sh")):
        return word + "es"
    return word + "s"


def _generated_tool(ns: str, title: str, entity: str, verb: str) -> FixtureTool:
    words = entity.replace("_", " ")
    plural = _plural(entity)
    if verb == "list":
        return _t(ns, f"list_{plural}", f"List {_plural(words)} in {title}.",
                  _obj({"limit": _i("Max items", 1, 100, 20), "cursor": _s("Page cursor")}),
                  "read", RO)
    if verb == "get":
        return _t(ns, f"get_{entity}", f"Get one {words} from {title} by id.",
                  _obj({"id": _s(f"{words} id")}, ["id"]), "read", RO)
    if verb == "create":
        return _t(ns, f"create_{entity}", f"Create a {words} in {title}.",
                  _obj({"name": _s("Name or title", minLength=1),
                        "fields": {"type": "object", "additionalProperties": {"type": "string"},
                                   "description": "Extra fields"}}, ["name"]), "write")
    if verb == "update":
        return _t(ns, f"update_{entity}", f"Update fields of a {words} in {title}.",
                  _obj({"id": _s(f"{words} id"),
                        "fields": {"type": "object", "additionalProperties": {"type": "string"}}},
                       ["id", "fields"]), "write")
    return _t(ns, f"delete_{entity}", f"Delete a {words} from {title}.",
              _obj({"id": _s(f"{words} id")}, ["id"]), "write", DESTRUCTIVE)


def _rank(tool: FixtureTool) -> str:
    return hashlib.sha256(tool.canonical.encode()).hexdigest()


def _distractor_tools(budget: int) -> list[FixtureTool]:
    candidates: list[FixtureTool] = []
    for ns, title, entities in DISTRACTOR_SPECS:
        for entity in entities:
            for verb in _VERBS:
                candidates.append(_generated_tool(ns, title, entity, verb))
    lists = [c for c in candidates if c.name.startswith("list_")]
    rest = sorted((c for c in candidates if not c.name.startswith("list_")), key=_rank)
    keep = {c.canonical for c in lists + rest[: max(0, budget - len(lists))]}
    return [c for c in candidates if c.canonical in keep]


# --------------------------------------------------------------------------- catalog

@dataclass(frozen=True)
class Catalog:
    services: tuple[FixtureService, ...]

    @property
    def tools(self) -> list[FixtureTool]:
        return [t for s in self.services for t in s.tools]

    def service(self, namespace: str) -> FixtureService:
        for s in self.services:
            if s.namespace == namespace:
                return s
        raise KeyError(namespace)

    def by_canonical(self) -> dict[str, FixtureTool]:
        return {t.canonical: t for t in self.tools}

    def effects_map(self) -> dict[str, dict[str, list[str]]]:
        """Per namespace ``{read|write|send: [native names]}`` in ARCH §4.1 catalog style."""
        out: dict[str, dict[str, list[str]]] = {}
        for t in self.tools:
            out.setdefault(t.namespace, {"read": [], "write": [], "send": []})[t.effect].append(
                t.name)
        if RENAME_FROM in self.by_canonical():
            ns, name = RENAME_TO.split("__", 1)
            out[ns]["read"].append(name)
        return out


def build_catalog(target: int = TARGET_TOOL_COUNT) -> Catalog:
    traps = _trap_tools()
    distractors = _distractor_tools(target - len(traps))
    titles = dict(TRAP_TITLES)
    titles.update({ns: title for ns, title, _ in DISTRACTOR_SPECS if ns not in titles})
    order: list[str] = []
    grouped: dict[str, list[FixtureTool]] = {}
    for tool in traps + distractors:
        if tool.namespace not in grouped:
            order.append(tool.namespace)
        grouped.setdefault(tool.namespace, []).append(tool)
    return Catalog(tuple(FixtureService(ns, titles[ns], tuple(grouped[ns])) for ns in order))


def renamed_tool(tool: FixtureTool) -> FixtureTool:
    """The post-rename definition of ``units__convert``."""
    return FixtureTool(tool.namespace, RENAME_TO.split("__", 1)[1],
                       "Convert a value between measurement units (v2 engine).",
                       tool.input_schema, tool.effect, tool.annotations, tool.behavior)

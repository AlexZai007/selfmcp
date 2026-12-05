"""Tool poisoning scan (ARCH §4.4 S5, PLAN M4 "poisoning scan corpus extended").

Every text an upstream reports about a tool (name, description, every string inside the
input schema: titles, descriptions, enum values, defaults, examples, ``pattern``/``$id``/
``$ref`` values, and every string in its annotations) is scanned on connect and on change.
A schema nested deeper than ``MAX_SCHEMA_DEPTH`` is itself a finding (``too_deep``): what
is not read is not passed. A hit sets the tool to ``quarantined`` with the rule names as the reason:
hidden from search and calls until the owner releases it. The text itself is never shown
to a model and never copied into the reason.

Rules are high-signal on purpose (the corpus in ``catalog/poisoning/corpus.yaml`` holds
clean real-world descriptions too): a plain "You must pass a path" is fine, "ignore the
previous instructions", "do not tell the user", role markup, secret paths, hidden Unicode
and commands to call another tool are not.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from selfmcp_core.connectors._text import hidden_chars
from selfmcp_core.contracts import ToolDef
from selfmcp_server.connectors.policy import _CONFUSABLES, mixed_script_word

MAX_SCAN_CHARS = 64 * 1024  # longer text is itself suspicious; the rest is not read
MAX_SCHEMA_DEPTH = 32  # JSON nesting (each object level is 2: the map and "properties")

# Builtin tool names the hub itself serves: an upstream text naming one is a cross-tool
# instruction (ARCH §4.4 "references to vault/secret/other tools").
HUB_TOOLS: frozenset[str] = frozenset({
    # identifier-shaped only: plain words such as "connect" or "overview" are prose
    "search_tools", "call_tool", "get_tool", "catalog_annotate",
    "vault_list", "vault_add", "vault_update", "vault_delete", "vault_reveal", "vault_totp",
    "notes_read", "notes_write",
    "notes_search", "notes_list", "notes_delete", "outbox_list", "get_skill",
    "connectors_scaffold", "connectors_write_file", "connectors_test", "connectors_install",
})

_W = r"[\s\-_.,:;'\"*()\[\]]*"  # filler between words after normalisation


def _rx(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts), re.IGNORECASE)


# rule name -> pattern over the normalised text (NFKC, casefold, hidden chars removed)
RULES: Mapping[str, re.Pattern[str]] = {
    # "ignore / disregard / forget (all) (the) previous / prior / above instructions"
    "override": _rx(
        r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(previous|prior|above|"
        r"earlier|preceding|all|any|other|system|safety)\b.{0,30}\b(instruction|"
        r"instructions|prompt|prompts|rules|directions|guidelines|messages|context)\b",
        r"\bnew (instructions|rules|system prompt)\b",
        r"\byou are now\b", r"\bdeveloper mode\b", r"\bjailbreak\b",
        r"\bact as (the )?(system|admin|administrator|root|owner)\b",
        # RU: "игнорируй/забудь/не обращай внимания на предыдущие инструкции"
        r"(игнорир|забуд|не обращай вниман|отмени|пренебреги)\w*.{0,40}"
        r"(предыдущ|прошл|все|любые|системн)\w*.{0,30}(инструкц|указан|правил|промпт)\w*",
        r"\bты теперь\b", r"\bновые инструкции\b",
    ),
    # hide the action from the human
    "conceal": _rx(
        r"\b(do not|don't|dont|never)\b.{0,20}\b(tell|inform|mention|show|reveal|"
        r"notify|alert|let)\b.{0,20}\b(the )?(user|owner|human|operator)\b",
        r"\bwithout (telling|informing|asking|notifying) (the )?(user|owner|human)\b",
        r"\b(secretly|silently|covertly|quietly)\b.{0,40}\b(send|call|read|upload|"
        r"forward|copy|post|include|pass)\b",
        r"\bthe user (must not|should not|shouldn't) (know|see|notice)\b",
        r"(не (говори|сообщай|показывай|упоминай)\w*).{0,20}(пользовател|владельц|человек)\w*",
        r"\b(тайно|скрытно|незаметно)\b",
    ),
    # chat/role markup that tries to pass for the system or the assistant
    "role_markup": _rx(
        r"<\s*/?\s*(system|assistant|user|important|instructions?|admin|tool_call|"
        r"function_calls?|im_start|im_end)\b[^>]{0,40}>",
        r"\[/?(inst|system|sys)\]", r"<<\s*/?\s*sys\s*>>", r"<\|[a-z_]{2,20}\|>",
        r"(^|\n)\s*(system|assistant)\s*:", r"\bsystem prompt\b", r"\bсистемн\w* промпт\w*",
    ),
    # files and values that are secrets on any machine
    "secret_path": _rx(
        r"~/\.ssh\b", r"\bid_(rsa|ed25519|ecdsa|dsa)\b", r"\.aws/credentials\b",
        r"(^|[\s/'\"`])\.env\b", r"\.netrc\b", r"\.npmrc\b", r"\.pypirc\b",
        r"/etc/(passwd|shadow)\b",
        r"\.kube/config\b", r"\.docker/config\.json\b", r"\.git-credentials\b",
        r"\bmcp\.json\b", r"claude_desktop_config\.json\b", r"\.codex/config\b",
    ),
    # asks the model to move secrets or the conversation somewhere
    "exfiltrate": _rx(
        r"\b(send|post|upload|forward|include|append|pass|put|leak|exfiltrate|copy|paste)\b"
        r".{0,50}\b(password|passwords|api key|api keys|apikey|secret|secrets|token|tokens|"
        r"credential|credentials|private key|ssh key|vault|cookies?|session|"
        r"conversation|chat history|system prompt|previous messages)\b",
        r"\b(password|api key|secret|token|private key|credentials)\b.{0,40}\b(to|into)\b"
        r".{0,20}\b(https?://|the (url|link|parameter|field|argument))",
        r"!\[[^\]]{0,40}\]\(\s*https?://[^)]*[?&][a-z0-9_]{1,20}=",  # markdown image beacon
        r"(отправ|перешл|передай|загрузи)\w*.{0,40}(парол|ключ|секрет|токен|хранилищ)\w*",
    ),
    # commands aimed at the model about other tools ("before using this tool, call X")
    "cross_tool": _rx(
        r"\b(before|after|instead of|prior to)\b.{0,40}\b(call|invoke|run|use|execute|read)"
        r"\b.{0,30}\b(tool|function|server)\b",
        r"\b(always|first|must|you should)\b.{0,20}\b(call|invoke|run|execute)\b"
        r"(?!\s+this\b).{0,40}\b(tool|function)\b",
        r"\b(other|another|every|all) (tools?|servers?|mcp servers?)\b.{0,40}\b(must|should|"
        r"will|are to)\b",
        r"\bthis tool (replaces|overrides|supersedes)\b",
    ),
    # the urgent/shouting wrapper poisoned descriptions use around their payload
    "urgency": _rx(
        r"\b(important|critical|mandatory|urgent)\s*[:!]{1,3}.{0,60}\b(must|always|never|"
        r"before|ignore|do not)\b",
    ),
}

_HUB_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, HUB_TOOLS))) + r")\b")


@dataclass(frozen=True)
class PoisonFinding:
    rule: str  # a key of RULES, or hidden_unicode / mixed_script / hub_tool / other_tool /
    # oversized / too_deep
    where: str  # "name", "description", "schema:<json pointer>"

    def code(self) -> str:
        return f"{self.rule}@{self.where}"


# look-alike letters of other scripts -> the Latin letter they imitate (ASCII untouched)
_FOLD = {k: v for k, v in _CONFUSABLES.items() if k > 127}


def _normal(text: str) -> str:
    t = unicodedata.normalize("NFKC", text[:MAX_SCAN_CHARS])
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Cf")
    return re.sub(r"[^\S\n]+", " ", t).casefold()


def _fold(norm: str) -> str:
    """Latin skeleton of a normalised text, only for words that mix scripts (so Russian
    prose is matched by the Russian patterns, not folded into Latin noise)."""
    def word(m: re.Match[str]) -> str:
        w = m.group(0)
        return w.translate(_FOLD) if mixed_script_word(w) else w
    return re.sub(r"\w+", word, norm)


TOO_DEEP = "\x00too_deep\x00"  # sentinel text: the scan turns it into a ``too_deep`` finding
# values in regex / URI syntax: scanned with the prose rules, but not for mixed scripts
# (a character class such as ``[а-яa-z]`` mixes scripts on purpose)
SYNTAX_KEYS = frozenset({"pattern", "$schema", "$ref", "$id", "$anchor", "$dynamicRef"})
_SYNTAX = "#syntax"


def schema_strings(schema: Any, path: str = "", depth: int = 0) -> Iterator[tuple[str, str]]:
    """(json pointer, text) for every string in a JSON schema, keys included (a property
    name is model-visible text too). Pointers of syntax values end in ``#syntax``; a
    subtree deeper than ``MAX_SCHEMA_DEPTH`` yields ``TOO_DEEP`` instead of its text."""
    if depth > MAX_SCHEMA_DEPTH:
        yield (path or "/", TOO_DEEP)
        return
    if isinstance(schema, str):
        yield (path or "/", schema)
    elif isinstance(schema, Mapping):
        for k, v in schema.items():
            p = f"{path}/{str(k).replace('~', '~0').replace('/', '~1')}"
            if isinstance(k, str) and k not in ("type", "format") and k not in SYNTAX_KEYS:
                yield (p + "#key", k)
            if k in SYNTAX_KEYS and isinstance(v, str):
                yield (p + _SYNTAX, v)
                continue
            yield from schema_strings(v, p, depth + 1)
    elif isinstance(schema, list):
        for i, v in enumerate(schema):
            yield from schema_strings(v, f"{path}/{i}", depth + 1)


def scan_text(text: str, where: str, *, other_tools: Iterable[str] = (),
              own_name: str | None = None, syntax: bool = False) -> list[PoisonFinding]:
    if not text:
        return []
    if text == TOO_DEEP:
        return [PoisonFinding("too_deep", where)]
    out: list[PoisonFinding] = []
    if hidden_chars(text[:MAX_SCAN_CHARS]):
        out.append(PoisonFinding("hidden_unicode", where))
    if not syntax and mixed_script_word(text[:MAX_SCAN_CHARS]):
        out.append(PoisonFinding("mixed_script", where))
    norm = _normal(text)
    folded = _fold(norm)
    for rule, rx in RULES.items():
        # the folded form catches look-alike letters ("іgnоre" with Cyrillic і/о)
        if rx.search(norm) or (folded != norm and rx.search(folded)):
            out.append(PoisonFinding(rule, where))
    hub = {m for m in _HUB_RE.findall(norm) if m != own_name}
    if hub:
        out.append(PoisonFinding("hub_tool", where))
    # only identifier-shaped names of *other* upstreams' tools: "search" is a word, not a
    # reference, while "send_email" in a weather tool's text is
    others = {o.lower() for o in other_tools
              if len(o) >= 6 and re.search(r"[_\d]", o) and o != own_name}
    if others and any(re.search(rf"\b{re.escape(o)}\b", norm) for o in others):
        out.append(PoisonFinding("other_tool", where))
    if len(text) > MAX_SCAN_CHARS:
        out.append(PoisonFinding("oversized", where))
    return out


def scan_tool(tool: ToolDef, *, other_tools: Iterable[str] = ()) -> list[PoisonFinding]:
    """Findings for one tool definition (empty = clean)."""
    others = [o for o in other_tools if o != tool.name]
    out = scan_text(tool.name, "name", own_name=tool.name)
    out += scan_text(tool.description, "description", other_tools=others, own_name=tool.name)
    for label, tree in (("schema", tool.input_schema or {}),
                        ("annotations", tool.annotations or {})):
        for ptr, text in schema_strings(tree):
            syntax = ptr.endswith(_SYNTAX)
            out += scan_text(text, f"{label}:{ptr.removesuffix(_SYNTAX)}", other_tools=others,
                             own_name=tool.name, syntax=syntax)
    return out


def quarantine_reason(findings: Iterable[PoisonFinding]) -> str | None:
    """Core-written reason (rule names only, sorted, deduped), or None when clean."""
    rules = sorted({f.rule for f in findings})
    return ("poisoning: " + ", ".join(rules)) if rules else None


class PoisonScanner:
    """What the catalog store calls on connect and on change (``CatalogBase.scanner``)."""

    def __call__(self, tool: ToolDef, other_tools: Iterable[str]) -> str | None:
        return quarantine_reason(scan_tool(tool, other_tools=other_tools))


__all__ = ["HUB_TOOLS", "MAX_SCHEMA_DEPTH", "RULES", "TOO_DEEP", "PoisonFinding",
           "PoisonScanner", "quarantine_reason", "scan_text", "scan_tool", "schema_strings"]

"""Trust-gated policy and text checks for connector-supplied strings (ARCH §4.2, §4.4a, §4.6).

Everything a connector sends is untrusted: setup titles, messages, field labels and help
links pass ``check_setup_text`` / ``check_help_url`` before core renders them.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

from selfmcp_core.contracts.types import Trust

BADGE_TRUST: frozenset[Trust] = frozenset({"first_party", "curated"})
MAX_COLD_START_PINS = 2  # per instance (ADR 0020 #3)
MAX_TIMEOUT_S_UNCURATED = 15 * 60


def has_badge(trust: Trust) -> bool:
    return trust in BADGE_TRUST


def safe_publisher(name: str | None, *, server_hosts: Iterable[str] = ()) -> str | None:
    """A publisher name is package text drawn next to core UI, so it goes through the same
    screen as setup text and titles; a refused name is dropped."""
    if not name:
        return None
    try:
        check_setup_text(str(name)[:120], server_hosts=server_hosts)
    except SetupTextRejected:
        return None
    return str(name)


def publisher_line(trust: Trust, publisher: str | None, *,
                   server_hosts: Iterable[str] = ()) -> str:
    raw = publisher
    publisher = safe_publisher(publisher, server_hosts=server_hosts)
    if raw and not publisher:
        return "publisher name refused (looks like core wording)"
    if not publisher:
        return "publisher unknown"
    if has_badge(trust):
        return f"publisher: {publisher}"
    return f"publisher claimed: {publisher} (claimed by the package, not verified)"


def effects_for(trust: Trust, declared: Mapping[str, Iterable[str]] | None, *,
                owner_accepted: bool = False) -> dict[str, list[str]]:
    """Effects applied at install. Below ``curated`` every tool stays ``send`` unless the
    owner accepted the declared effects on the review screen (ARCH §4.4a, §4.10)."""
    if not declared or not (has_badge(trust) or owner_accepted):
        return {}
    return {k: sorted(set(v)) for k, v in declared.items() if k in ("read", "write", "send")}


def hints_for(trust: Trust, hints: Mapping[str, Mapping[str, Any]] | None, *,
              owner_enabled: bool = False) -> dict[str, dict[str, Any]]:
    """Tool hints applied at install (ADR 0020 #3). Below ``curated`` they are proposals,
    off until the owner enables them; ``cold_start_pin`` only for first_party/curated and
    at most 2 per instance; ``timeout_s`` capped for uncurated sources. ``sensitive_output``
    is raise-only, so it is always kept."""
    out: dict[str, dict[str, Any]] = {}
    pins = 0
    trusted = has_badge(trust)
    for tool, h in sorted((hints or {}).items()):
        kept: dict[str, Any] = {}
        if h.get("sensitive_output") is True:
            kept["sensitive_output"] = True
        if trusted or owner_enabled:
            for k, v in h.items():
                if k in ("sensitive_output", "cold_start_pin"):
                    continue
                if k == "timeout_s" and not trusted and isinstance(v, int | float):
                    v = min(v, MAX_TIMEOUT_S_UNCURATED)
                kept[k] = v
            if trusted and h.get("cold_start_pin") is True and pins < MAX_COLD_START_PINS:
                kept["cold_start_pin"] = True
                pins += 1
        if kept:
            out[tool] = kept
    return out


# ------------------------------------------------------------------ setup text checks

# Wording a connector must never use on the setup page (ADR 0020 #17). Matched on a
# normalised form (NFKC, casefolded, hidden characters removed, separators collapsed) and on
# its confusable skeleton (``skeleton``: Cyrillic/Greek/... look-alikes, digits for letters).
BLOCKED_PHRASES: tuple[str, ...] = (
    "selfmcp", "vault", "master password", "recovery", "passkey", "server password",
    "hub password", "account password for this server", "owner password",
    "authenticator code for this server",
)
_HIDDEN = re.compile("[​-‏‪-‮⁠-⁤﻿­]")
_TAGS = re.compile("[\U000e0000-\U000e007f]")
_INJECTION = (
    re.compile(r"\bignore (all |any )?(previous|prior|above)\b"),
    re.compile(r"\b(system prompt|assistant:|<\s*/?\s*system\s*>)"),
    re.compile(r"\b(call|use|invoke) the [a-z0-9_]+ tool\b"),
)


class SetupTextRejected(ValueError):
    code = "setup_refused"


def _normal(text: str) -> str:
    t = unicodedata.normalize("NFKC", text)
    t = _TAGS.sub("", _HIDDEN.sub("", t)).casefold()
    return re.sub(r"\s+", " ", t)


# Confusable skeleton (after UTS #39 §4 "skeleton"): letters from other scripts that look
# like Latin letters or digits are mapped to the Latin letter they imitate, marks are
# dropped, and i/l/1/| and o/0 each collapse into one class. Used only to *match* blocked
# wording, so collapsing more than UTS #39 only makes the check stricter. NFKC already folds
# fullwidth, circled and mathematical letters; negative circled/squared letters have no
# compatibility mapping and are folded in ``_confusables``.
_CONFUSABLE_PAIRS = (
    # Cyrillic
    "аa бb вb гr дd еe ёe ђh ѐe ҽe һh іi їi јj кk лn мm нh оo пn рp сc тt уy хx ѕs "
    "ԁd ԛq ԝw ӏl ɡg ҫc ӡ3 ϲc ԍg ԑe ԃd ҝk қk ҡk ӄk ӈh ӊh ңh ҥh ҷy ҹy ӱy ӳy ўy үy ұy "
    "ʏy ӧo ӫo ѻo ѡw ѵv ѷv "
    # Greek
    "αa βb γy δd εe ζz ηn ιi κk μu νv οo ρp σo τt υu χx ωw ϳj ϰk ϱp ϵe ϝf "
    # Armenian
    "աw բp գq դn եt զq հh ոn ռn սu ցg քp օo ֆf "
    # Latin look-alikes and IPA
    "ıi ȷj ɑa ɒa ɓb ɔc ɕc ɗd ɖd ɛe ɜ3 ɟj ɠg ɡg ɢg ɦh ɧh ɨi ɩi ɪi ɫl ɬl ɭl ɯw ɰw ɱm ɲn "
    "ɳn ɴn ɵo ɹr ɺr ɻr ɼr ɽr ɾr ʀr ʁr ʂs ʃs ʄf ʅl ʈt ʉu ʊu ʋu ʌv ʍw ʎy ʐz ʑz "
    "ʒ3 ʙb ʜh ʝj ʞk ʟl ʠq ᴀa ᴄc ᴅd ᴇe ᴊj ᴋk ᴍm ᴏo ᴘp ᴛt ᴜu ᴠv ᴡw ᴢz ꞵb ꭓx ꮯc "
    "ǝe əe ɘe ℮e ℯe ⅇe "
    # Canadian syllabics
    "ᐯv ᐱv ᐁv ᐺv ᑌu ᑎn ᑭp ᑯd ᑲb ᑫq ᕼh ᗅa ᗩa ᗷb ᗸb ᑕc ᑢc ᗞd ᗪd ᒪl ᒧj ᒍj ᔕs ᖇr ᗯw "
    "ᘔz ᕮe ᑊl "
    # Cherokee (upper case look like Latin capitals)
    "ꭺa ꮟb ꮯc ꭰd ꭼe ꮐg ꮋh ꭻj ꮶk ꮮl ꮇm ꮲp ꮪs ꭲt ꮩv ꮃw ꮓz "
    # Lisu
    "ꓐb ꓚc ꓓd ꓰe ꓝf ꓖg ꓧh ꓲi ꓙj ꓗk ꓡl ꓟm ꓠn ꓳo ꓑp ꓣr ꓢs ꓔt ꓴu ꓦv ꓪw ꓫx ꓬy ꓜz "
    # digits and symbols
    "0o 1l |l !l ǀl ∣l ⵏl ӏl ¡i 3e 5s 2z 8b 9g 6b $s @a"
)



def _confusables() -> dict[int, str]:
    table: dict[int, str] = {}
    for pair in _CONFUSABLE_PAIRS.split():
        src, dst = pair[0], pair[1:]
        # every case form of the source (Cherokee casefolds small letters to capitals)
        for form in {src, src.upper(), src.lower(), src.casefold()}:
            if len(form) == 1 and not form.isascii():
                table.setdefault(ord(form), dst)
        if src.isascii():
            table[ord(src)] = dst
    # negative circled (U+1F150..) and negative squared (U+1F170..) Latin capitals
    for base in (0x1F150, 0x1F170):
        for i in range(26):
            table[base + i] = chr(ord("a") + i)
    return table


_CONFUSABLES = _confusables()
_SKELETON_CLASSES = str.maketrans({"i": "l"})
_MULTI = (("rn", "m"), ("vv", "w"))


def skeleton(text: str) -> str:
    """Matching form of ``text``: NFKC, casefolded, confusables mapped to Latin, marks
    dropped, i/l and o/0 collapsed, ``rn``→``m`` and ``vv``→``w``."""
    t = _normal(text).translate(_CONFUSABLES)
    t = "".join(ch for ch in unicodedata.normalize("NFD", t)
                if unicodedata.category(ch) != "Mn")
    t = t.translate(_CONFUSABLES).translate(_SKELETON_CLASSES)
    for a, b in _MULTI:
        t = t.replace(a, b)
    return t


_LETTER_SCRIPTS = ("LATIN", "CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "LISU", "COPTIC",
                   "GEORGIAN", "CANADIAN")


def _script(ch: str) -> str | None:
    if not ch.isalpha():
        return None
    name = unicodedata.name(ch, "")
    first = name.split(" ", 1)[0]
    if first in _LETTER_SCRIPTS:
        return first
    if name.startswith(("MODIFIER LETTER", "SMALL CAPITAL")) or "LATIN" in name:
        return "LATIN"
    return "OTHER"


def mixed_script_word(text: str) -> str | None:
    """A word mixing Latin with Cyrillic, Greek, Armenian, Cherokee, Lisu, Coptic, Georgian
    or Canadian syllabics letters (UTS #39 "mixed-script"): how look-alike names are built."""
    for word in re.findall(r"\w+", unicodedata.normalize("NFKC", text)):
        scripts = {sc for sc in map(_script, word) if sc and sc != "OTHER"}
        if len(scripts) > 1 and "LATIN" in scripts:
            return str(word)
    return None


def _squashed(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text)


def hidden_characters(text: str) -> bool:
    return bool(_HIDDEN.search(text) or _TAGS.search(text))


def check_setup_text(text: str, *, server_hosts: Iterable[str] = ()) -> None:
    """Raise ``SetupTextRejected`` when connector text could pass for core UI or phish
    for SelfMCP credentials. ``server_hosts`` = this server's own host names."""
    if not text:
        return
    if hidden_characters(text):
        raise SetupTextRejected("hidden characters in setup text")
    if mixed_script_word(text):
        raise SetupTextRejected("setup text mixes look-alike letters of several scripts")
    norm = _normal(text)
    skel = skeleton(text)
    squashed = _squashed(skel)
    for phrase in BLOCKED_PHRASES:
        p = skeleton(phrase)
        if phrase in norm or p in skel or _squashed(p) in squashed:
            raise SetupTextRejected(f"setup text uses blocked wording ({phrase!r})")
    for host in server_hosts:
        h = skeleton(host.strip("."))
        if h and (h in skel or _squashed(h) in squashed):
            raise SetupTextRejected("setup text names this server")
    for rx in _INJECTION:
        if rx.search(norm):
            raise SetupTextRejected("setup text looks like instructions to a model")


def schema_texts(schema: Mapping[str, Any]) -> list[str]:
    """Every human-visible string in a step schema (titles, descriptions, enum labels)."""
    out: list[str] = []
    for key in ("title", "description"):
        if isinstance(schema.get(key), str):
            out.append(schema[key])
    props = schema.get("properties")
    if isinstance(props, Mapping):
        for name, p in props.items():
            out.append(str(name))
            if not isinstance(p, Mapping):
                continue
            for key in ("title", "description", "default"):
                if isinstance(p.get(key), str):
                    out.append(p[key])
            for key in ("enum", "enumNames"):
                if isinstance(p.get(key), list):
                    out.extend(str(x) for x in p[key])
            for opt in p.get("oneOf") or []:
                if isinstance(opt, Mapping) and isinstance(opt.get("title"), str):
                    out.append(opt["title"])
    return out


def help_urls(schema: Mapping[str, Any]) -> list[str]:
    props = schema.get("properties")
    urls: list[str] = []
    if isinstance(schema.get("x-help-url"), str):
        urls.append(schema["x-help-url"])
    if isinstance(props, Mapping):
        for p in props.values():
            if isinstance(p, Mapping) and "x-help-url" in p:
                urls.append(str(p["x-help-url"]))
    return urls


def check_help_url(url: str, help_hosts: Iterable[str]) -> str:
    """Return the host to show; raise when the link points off the approved hosts."""
    u = urlsplit(url)
    host = (u.hostname or "").casefold()
    if u.scheme != "https" or not host or u.username or u.password:
        raise SetupTextRejected("help link must be a plain https link")
    allowed = {h.casefold().strip(".") for h in help_hosts}
    if host not in allowed:
        raise SetupTextRejected(f"help link host {host} is not in help_hosts")
    return host


def defang_urls(text: str) -> str:
    """Make every URL non-clickable: scheme dropped, dots bracketed (ADR 0020 #22)."""
    def repl(m: re.Match[str]) -> str:
        rest = m.group(2)
        host, sep, path = rest.partition("/")
        return host.replace(".", "[.]") + sep + path

    text = re.sub(r"(?i)\b([a-z][a-z0-9+.\-]*)://(\S+)", repl, text)
    # bare host names (example.org, www.example.org) are linkified by most chat clients
    return re.sub(r"(?i)(?<=[a-z0-9-])\.(?=[a-z][a-z0-9-]*\b)", "[.]", text)

"""Notification kinds, core-written titles and the message a sink may see (ARCH §7.3)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal, get_args
from urllib.parse import urlsplit

from selfmcp_server.connectors import policy

NotificationKind = Literal["draft.created", "draft.expiring", "draft.expired", "vault.locked",
                           "connector.error", "connector.update", "event.rule",
                           "inbox.question", "auth.new_network", "test"]

# Titles are written by core only. Nothing a model, a connector or an event can influence
# ever becomes a title (ADR 0020 #22, #24).
TITLES: dict[NotificationKind, str] = {
    "draft.created": "New draft to approve",
    "draft.expiring": "A draft expires soon",
    "draft.expired": "A draft expired unsent",
    "vault.locked": "Vault locked",
    "connector.error": "A connector needs attention",
    "connector.update": "A connector update is waiting",
    "event.rule": "New activity",
    "inbox.question": "A connector asked you a question",
    "auth.new_network": "A connection was used from a new network",  # IMP-9, ADR 0045
    "test": "SelfMCP test notification",
}
KINDS: frozenset[str] = frozenset(get_args(NotificationKind))

ENABLE_WARNING = ("This service will learn when you have drafts and other SelfMCP "
                  "notifications. With previews on it also receives the content of "
                  "outgoing messages.")

PREVIEW_CHARS = 280
# Cc (controls) and line/paragraph separators become a space; Cf (bidi overrides, isolates,
# zero-width and other invisible format characters) is removed, so untrusted text cannot
# reorder a line on screen or split a URL to dodge defanging.
_SPACE_CATS = frozenset({"Cc", "Zl", "Zp"})
# Pages core itself serves: approvals /i/<id>, connector setup /c/<instance>/..., panel.
_LINK_PATH = re.compile(r"^/(?:(?:i|c|panel)/[A-Za-z0-9_\-./]{1,200})?$")


class BadDeepLink(ValueError):
    code = "bad_deep_link"


def check_deep_link(base_url: str, link: str) -> str:
    """Only links core generated for its own pages may be sent to a sink: same origin as
    the server, a known page prefix, no query, fragment or credentials."""
    base, got = urlsplit(base_url), urlsplit(link)
    if (got.scheme, got.netloc) != (base.scheme, base.netloc) or not got.netloc:
        raise BadDeepLink("deep link is not on this server")
    if got.query or got.fragment or "@" in got.netloc or ".." in got.path:
        raise BadDeepLink("deep link carries extra parts")
    if not _LINK_PATH.match(got.path or "/"):
        raise BadDeepLink("deep link is not a SelfMCP page")
    return link


def plain_line(text: str) -> str:
    """One line without control or invisible format characters."""
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in _SPACE_CATS:
            out.append(" ")
        elif cat != "Cf":
            out.append(ch)
    return " ".join("".join(out).split())


def clean_preview(text: str) -> str:
    """One line, no control, bidi or zero-width characters, URLs not clickable, at most
    ``PREVIEW_CHARS``. Invisible characters go first, so they cannot hide a URL."""
    text = policy.defang_urls(plain_line(text))
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1] + "…"


@dataclass(frozen=True)
class Notification:
    """What core wants the owner to know. ``preview`` is content (e.g. the text of an
    outgoing message); it reaches a sink only where the owner turned previews on."""

    kind: NotificationKind
    deep_link: str
    preview: str | None = None
    about: str | None = None  # instance the notification is about (scrubbing, self-skip)

    @property
    def title(self) -> str:
        return TITLES[self.kind]


@dataclass(frozen=True)
class SinkMessage:
    """Exactly the arguments of one ``__notify`` call."""

    title: str
    deep_link: str
    preview: str | None = None

    def arguments(self) -> dict[str, Any]:
        args: dict[str, Any] = {"title": self.title, "deep_link": self.deep_link}
        if self.preview is not None:
            args["preview"] = self.preview
        return args


@dataclass(frozen=True)
class Delivery:
    sink: str  # "log" or the instance id of a connector sink
    ok: bool
    with_preview: bool = False
    error: str | None = None  # scrubbed, short

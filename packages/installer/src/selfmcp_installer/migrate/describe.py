"""What an MCP server does, in a few plain words, for the placement screen.

Order: the catalog's own description (a curated or first-party match), then a small
table of well-known names, then what inference saw ("npm package x", "remote MCP server
at host"). Built only from names and our own vocabulary, never from an entry's values.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# name fragment -> what it does (first match wins; checked in this order)
KNOWN: tuple[tuple[str, str], ...] = (
    ("telegram", "Reads and sends your Telegram messages"),
    ("gmail", "Reads and sends your Gmail email"),
    ("google-workspace", "Gmail, Google Drive, Docs and Calendar"),
    ("gdrive", "Files in your Google Drive"),
    ("calendar", "Your calendar and events"),
    ("slack", "Reads and sends Slack messages"),
    ("notion", "Pages and databases in Notion"),
    ("linear", "Issues and projects in Linear"),
    ("jira", "Issues in Jira"),
    ("github", "Repositories, issues and pull requests on GitHub"),
    ("gitlab", "Repositories and merge requests on GitLab"),
    ("linkedin", "Your LinkedIn profile and posts"),
    ("twitter", "Posts on X (Twitter)"),
    ("stripe", "Payments and customers in Stripe"),
    ("figma", "Reads and edits Figma designs"),
    ("blender", "Drives Blender on this computer"),
    ("playwright", "Drives a web browser"),
    ("puppeteer", "Drives a web browser"),
    ("browser", "Drives a web browser"),
    ("chrome", "Drives Google Chrome"),
    ("safari", "Drives Safari with your sign-ins"),
    ("computer-use", "Controls this computer's screen, mouse and keyboard"),
    ("applescript", "Runs AppleScript on this computer"),
    ("filesystem", "Reads and writes files on this computer"),
    ("postgres", "Queries a Postgres database"),
    ("sqlite", "Queries a SQLite database"),
    ("supabase", "Your Supabase projects and database"),
    ("dokploy", "Manages apps on your Dokploy server"),
    ("docker", "Manages Docker containers"),
    ("fetch", "Fetches web pages"),
    ("search", "Searches the web"),
    ("context7", "Up-to-date docs for code libraries"),
    ("memory", "A small memory store for the AI"),
    ("image", "Makes images with AI"),
    ("video", "Makes videos with AI"),
    ("krea", "Makes images and videos with Krea"),
    ("twenty", "Your Twenty CRM"),
    ("metasploit", "Security testing tools"),
    ("time", "Time and time zones"),
)
_GENERIC = re.compile(r"^(npm|pypi|oci|nuget|cargo) package (.+?)\.?$", re.I)


def describe(name: str, inference: Mapping[str, Any] | None) -> str:
    inf = inference or {}
    draft = inf.get("draft") if isinstance(inf.get("draft"), Mapping) else None
    desc = str((draft or {}).get("description") or "").strip()
    if desc and inf.get("catalog_id"):
        return _first_sentence(desc)
    low = name.lower()
    for frag, what in KNOWN:
        if frag in low:
            return what
    m = _GENERIC.match(desc)
    if m:
        return f"Runs the {m.group(1).lower()} package {m.group(2)}"
    if desc:
        return _first_sentence(desc)
    return "An MCP server from your AI app settings"


def _first_sentence(text: str, room: int = 90) -> str:
    s = text.split(". ")[0].strip().rstrip(".")
    return s if len(s) <= room else s[:room - 1].rsplit(" ", 1)[0] + "…"

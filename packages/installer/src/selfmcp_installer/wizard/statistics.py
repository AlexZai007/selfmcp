"""The statistics disclosure shown before the choice (ARCH §12.2, S23, §22 D5).

On by default (REQ, opt-out), but nothing is sent before this choice, and the page shows
exactly what would be sent: the daily report and the hourly heartbeat (ADR 0105). The
text is data so a test can pin it.
"""

from __future__ import annotations

TITLE = "Minimal usage statistics"

DISCLOSURE = (
    "SelfMCP can send anonymous usage statistics so the project knows how many servers "
    "run it, which versions to keep updating, and which bugs to fix first. Nothing has "
    "been sent so far, and nothing is sent unless you leave this on.\n"
    "Every hour, a heartbeat: a random install id made on your server (you can replace "
    "it any time), version, Cloud or Local mode, how many AI apps used the server in the "
    "last hour (0, 1, 2-3, 4+), which kinds (Claude Code, Claude web/desktop, Codex, "
    "other), how many tool calls as a range (0, 1-10, 11-100, 100+) and how many "
    "connectors are installed as a range.\n"
    "Once a day, a report with an id that changes every day: version; operating system "
    "type; memory size range; mode; connected AI apps of each kind as a range; which "
    "built-in modules are on; error types; health counters (for example searches that "
    "found nothing); names of popular catalog connectors from a published list only.\n"
    "Never sent: your notes, files, messages, passwords, vault items, tool names or "
    "arguments, names of your own connectors, your server address. The collector does "
    "not store IP addresses.\n"
    "You can turn this off later in the panel (Advanced, Usage statistics), which shows "
    "the last heartbeat and report exactly as sent."
)

# What the payload may contain, for tests that compare the disclosure to the payload (M6).
PAYLOAD_FIELDS: tuple[str, ...] = (
    "version", "os_bucket", "ram_bucket", "mode", "client_family_buckets", "modules",
    "error_kinds", "health_counters", "catalog_ids_allow_listed", "daily_id")
# What the hourly heartbeat may contain (ADR 0105), pinned to ``HEARTBEAT_FIELDS``.
HEARTBEAT_FIELDS: tuple[str, ...] = (
    "install_id", "version", "mode", "active_clients", "client_families", "calls",
    "connectors")

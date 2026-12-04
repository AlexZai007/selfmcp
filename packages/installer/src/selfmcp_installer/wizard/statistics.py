"""The statistics disclosure shown before the choice (ARCH §12.2, S23, §22 D5).

On by default (REQ, opt-out), but nothing is sent before this choice, and the page shows
exactly what would be sent. The text is data so a test can pin it.
"""

from __future__ import annotations

TITLE = "Minimal usage statistics"

DISCLOSURE = (
    "SelfMCP can send minimal usage statistics once a day to help fix bugs. Nothing has "
    "been sent so far, and nothing is sent unless you leave this on.\n"
    "What is sent: installer and server version; operating system type; memory size "
    "range; Cloud or Local mode; how many AI apps of each kind are connected, as a range "
    "(0, 1-10, 11-100, 100+); which built-in modules are on; error types; health counters "
    "(for example searches that found nothing); names of popular catalog connectors from "
    "a published list only.\n"
    "Never sent: your notes, files, messages, passwords, vault items, tool arguments, "
    "names of your own connectors, your server address or a lasting id. The id changes "
    "every day, and a relay removes your IP address before anything is stored.\n"
    "You can change this later in the panel (Advanced), and the panel shows the last "
    "payload exactly as sent."
)

# What the payload may contain, for tests that compare the disclosure to the payload (M6).
PAYLOAD_FIELDS: tuple[str, ...] = (
    "version", "os_bucket", "ram_bucket", "mode", "client_family_buckets", "modules",
    "error_kinds", "health_counters", "catalog_ids_allow_listed", "daily_id")

"""Redaction (ARCH §13.6, WS-Filter): reviewed detections → vault items with generic
titles, placeholders ``«vault:<ref>»`` in the text, and the redaction map."""

from selfmcp_installer.redaction.build import (
    FileChanged,
    NotReviewed,
    RedactionBundle,
    VaultItem,
    build,
    restore_all,
    restore_text,
)

__all__ = ["FileChanged", "NotReviewed", "RedactionBundle", "VaultItem", "build", "restore_all",
           "restore_text"]

"""Shared literal types (PLAN M1 Interfaces)."""

from __future__ import annotations

from typing import Literal

Effect = Literal["read", "write", "send"]
ClientFamily = Literal["claude-code", "claude-web", "codex", "other"]
Mode = Literal["full", "compact"]
CallStatus = Literal[
    "ok", "error", "denied", "pending_confirmation", "running", "vault_locked",
    "timeout", "hallucinated", "quarantined",
]
EventTopic = Literal["catalog_changed", "prompts_changed"]

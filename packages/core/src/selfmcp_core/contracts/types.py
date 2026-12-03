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

# ---- M2a (ADR 0017, 0018, 0020) ---------------------------------------------------------

# Who: "owner" | "guest:<uuid>" ("member:<uuid>" reserved, out of alpha). ARCH §5.5.
PrincipalKind = Literal["owner", "guest"]

# What serves a tool. "remote"/"runner" are the M1 kinds, accepted until WS-C6 moves the
# gateway to ``connector`` + ``SourceKind`` (fix F7); new code must not produce them.
ProviderKind = Literal["builtin", "connector"]
LegacyProviderKind = Literal["remote", "runner"]
AnyProviderKind = Literal["builtin", "connector", "remote", "runner"]

# Connector sources (ARCH §4.4). ``ai`` scaffolds are ``local`` sources with trust ``ai``.
SourceKind = Literal["remote", "npm", "pypi", "oci", "git", "local"]

# Derived by core from the source, never read from a manifest (ARCH §4.4a, ADR 0020 #2).
# Ordered from most to least trusted.
Trust = Literal["first_party", "curated", "community", "user", "ai"]
TRUST_ORDER: tuple[Trust, ...] = ("first_party", "curated", "community", "user", "ai")

InstanceCardinality = Literal["single", "multiple"]
RunMode = Literal["on_demand", "service"]
EgressMode = Literal["none", "allow", "public"]
AuthKind = Literal["none", "api_key", "oauth", "interactive"]
Transport = Literal["stdio", "streamable-http", "sse"]
Placement = Literal["server", "device"]

# Instance lifecycle (ARCH §4.1). M1 rows use "active"/"disabled"; both stay readable.
InstanceState = Literal[
    "draft", "installing", "needs_config", "authenticating", "ready", "stopped", "running",
    "degraded", "auth_required", "error", "removed",
]

# Where pasted text came from (ARCH §4.14, ADR 0020 #12/#13): model-channel secrets are
# dropped, owner-channel secrets may pre-fill slots.
InputChannel = Literal["model", "owner"]

# Devices (ARCH §5.5, ADR 0020 #28/#29). Devices are never permission subjects.
DeviceKind = Literal["computer", "account_surface", "cloud_session"]
FactSource = Literal["installer", "helper", "owner"]
FactKey = Literal["os", "os_version", "apps", "accounts", "local_mcps", "shell"]
Applicability = Literal["applies", "does_not_apply", "unknown"]

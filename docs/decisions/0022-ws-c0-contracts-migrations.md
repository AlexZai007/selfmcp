# 0022 — WS-C0: M2a contracts, migration 0003, dependency lock

Date: 2026-12-03. Status: accepted (done locally). Implements PLAN M2a WS-C0: fixes F7, F8,
F11 at the contract level; ADR 0017, 0018, 0020 #2/#5/#19/#22/#23/#28-#33/#40. Touches
ARCH §4.2a, §5.5, §16.

## Context
Every other M2a workstream codes against these contracts and fakes, and only WS-C0 may
edit `pyproject.toml`, `uv.lock`, migrations and contracts. M1 code must keep working
unchanged until WS-C6/WS-C3/WS-C5 move it over.

## Decisions
1. **Backward-compatible contracts.** New fields have safe defaults: `Principal.principal_id`
   (derived `owner`; guests must be `guest:<uuid>`; `kind` is authoritative, an owner can
   never carry a guest id and an M1-style guest without an id gets `guest:<connection_id>`),
   `Principal.client_verified=False`, `CallContext.device=None`, `CallRecord.principal_id`.
   `Principal.verified_family` is the only family a permission rule may use (IMP-2).
2. **Provider kind (F7).** `ToolProvider` members are read-only properties; `kind` accepts
   `builtin|connector` plus the M1 `remote|runner` until WS-C6 removes them.
   `ConnectorToolProvider` adds `source_kind`, `connector_id`, `trust`, `title`.
3. **Manifest is structural.** `contracts.ConnectorManifest` is a Protocol over the fields
   core needs, so contracts stay free of third-party imports and WS-C1's pydantic model
   satisfies it without a dependency cycle. It has no trust field. Trust is derived from a
   `SourceOrigin` (facts core observed: image/catalog/registry/paste/git/upload/ai, path,
   digest, channel).
4. **Setup results are parsed strictly in core** (`parse_setup_result`: shape, sizes, step id
   grammar, reserved names); block list, `help_hosts` and output-slot checks stay in WS-C3.
   `SetupResult.secret_outputs` is excluded from `repr`.
5. **Events carry no principal** (IMP-8); `EventCaps` holds the ADR 0020 #23 numbers;
   `NotificationRule.matches` requires the same instance and type (#22).
6. **Migration 0003 (expand-only).** New tables `device`, `device_fact` (PK device+key+value),
   `connector`, `connector_source`, `connector_update`, `connector_event` (`data_json` for
   non-sensitive, `data_ciphertext` for sensitive, `size_bytes` for the byte cap),
   `notification_rule` (FK `upstream_id`), `connector_audit`; new columns
   `client_connection.{principal_id NOT NULL DEFAULT 'owner', client_verified}`,
   `tool_call.{principal_id NULL, client_verified}`, `upstream.{connector_id FK, title,
   run_mode, notify_enabled, notify_previews, account_label}`. No FK from existing
   `device_id` columns: M1 rows predate the table. `connector_source` hangs off
   `connector_id`, not `upstream_id` (artifacts are per connector, ARCH §4.2a); ARCH §16 updated.
7. **Dependencies pre-declared, lock final for M2a.** Core: `pyyaml`, `jsonschema`,
   `packaging` (WS-C1). New workspace members with skeletons: `selfmcp-connector-sdk`
   (stdlib only), `selfmcp-orchestrator` (`starlette`, `uvicorn`, `httpx` over the Docker
   Unix socket at API 1.45, `pydantic`, `pyyaml`; no docker SDK, no aiohttp), `selfmcp-bridge`
   and `selfmcp-egress-proxy` (stdlib only: they run inside runner images and the bridge has
   a 15 MB RSS budget, #34). Root group `connectors` (default): `mcp`, `aioimaplib`,
   `aiosmtplib` so `uv run pytest connectors` works; connectors keep their own lock and are
   excluded from the workspace. Registry tests use CLIs (`npm`, `uv publish`, `docker`),
   no Python client. Playwright, Telethon and aiogram are not added (M2b/M3).
8. Pytest markers `m2a`, `m2b`, `connectors`, `runners`, `registries`, `mail`, `devices`,
   `security` and test path `connectors/` are registered now.

## Why
Defaults and read-only protocol members let the new contracts land first without touching
modules owned by other workstreams, while making the forgeable values (trust, principal on
events, unverified families) impossible to express in the types.

## Results (local)
`uv run ruff check .` ok; `uv run mypy packages` ok (164 files); licence gate ok;
`SELFMCP_REQUIRE_DB=1 ... uv run pytest packages -q` 771 passed, 1 skipped;
`uv run pytest tests/integration -m "m1 or not e2e"` 7 passed; `selfmcp db check` clean.

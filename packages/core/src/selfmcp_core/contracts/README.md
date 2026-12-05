# contracts

Purpose: the interfaces workstreams code against (PLAN M1 "Interfaces", M2a WS-C0, M3, M4),
so they can be built in parallel. Pure types and pure validators: no I/O, no third-party imports.

Interface (import from `selfmcp_core.contracts`):
- `types` — `Effect`, `ClientFamily`, `Mode`, `CallStatus`, `EventTopic`, `Trust`,
  `SourceKind`, `ProviderKind`, `InstanceState`, `RunMode`, `EgressMode`, `AuthKind`, ...
- `auth` — `Principal` v3 (`owner` | `guest:<uuid>`, `verified_family` for IMP-2)
- `devices` — `DeviceView`, `DeviceRegistry`, `ApplicabilityChecker`, `AppliesSpec`
- `tools` — `ToolDef`, `ToolResult` (+ `input_required`), `ToolProvider`
- `dispatch` — `CallContext`, `CallOutcome`, `Dispatcher`, `UpstreamRegistry`
- `connectors` — manifest surface, `ConnectorRecord` vs `InstanceRecord`, setup, events,
  `SecretSink`, reserved names; `calllog`, `events`, `profile`, `secrets`, `outbox`
- M3 `approvals` (`challenge`/`verify`/`consume`, `challenge_digest`), `vault` (vaultd RPC
  schema), `scopes` (split scopes, presets, `ToolNeeds`), `inbox`, `panel`
- M4 `curated` (curated entries, tag template, registry snapshot, bulk effects review,
  `catalog_annotate`), `semantic` (`Embedder`, `semantic_enabled`, `SearchWeights`,
  `Tagger`, `check_tag_result`), `skills` (skills rule + `ProfileStore`,
  `extract_summary`), `files` (`FileStore`, signed URLs), `notes_git` (pre-receive rules),
  `scaffold` (`SCAFFOLD_TOOLS`, limits, validators, OCI/build/launcher rules)
- M6 `releases` (`release.json`, minisign formats, `decide`, apply window, `KeyRing`),
  `updater` (phases, `advance`, `rollback_plan`, maintenance, health gate, state, ports),
  `backups` (targets, sources, retention, `RESTORE_ORDER`), `bundle` (export archive
  format, table policy), `stats` (payload schema, buckets, relay check, send rule)
- M7 `spaces` (links, `LinkPerms`, `SpaceScope`, guest surface, provenance, thread, login)

Decisions: ADR 0003 (M1), 0022 (M2a), 0040 (M3), 0050 (M4), 0074 (M6), 0088 (M7). Changing a contract = foundation
change.
Test: `uv run pytest packages/core/tests/test_contracts.py packages/core/tests/contracts -q`.

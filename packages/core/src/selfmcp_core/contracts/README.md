# contracts

Purpose: the interfaces workstreams code against (PLAN M1 "Interfaces"), so they can be
built in parallel. Pure types: no I/O, no third-party imports.

Interface (import from `selfmcp_core.contracts`):
- `types` — `Effect`, `ClientFamily`, `Mode`, `CallStatus`, `EventTopic`
- `auth` — `Principal` (frozen; `kind`/`space_id`/`link_id` reserved for M7 guests)
- `tools` — `ToolDef`, `ToolResult` (`ToolResult.text(...)` helper), `ToolProvider`
- `catalog` — `CatalogEntry`, `SearchHit`, `Resolution`, `CatalogDiff`, `CatalogStore`,
  `ToolView`, `PinChange`, `TieringEngine`
- `dispatch` — `CallContext`, `CallOutcome`, `Dispatcher`, `UpstreamHealth`, `UpstreamRegistry`
- `calllog` — `CallRecord` (no args, only `args_hash`), `CallLog`
- `events` — `EventBus`; `secrets` — `SecretResolver`, `VaultLocked`, `SecretNotAllowed`
- `outbox` — `Draft`, `Approval`, `Outbox`; `profile` — `ProfileSource`

Types not spelled out in PLAN (`CatalogDiff`, `PinChange`, `UpstreamHealth`, `Draft`,
`Approval`, `CallRecord` fields, secret errors) are defined here; see ADR 0003.

Changing a contract = WS0 change: ask in your PR description.
Test: `uv run pytest packages/core/tests/test_contracts.py -q`.

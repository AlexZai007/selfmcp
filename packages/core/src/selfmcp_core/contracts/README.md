# contracts

Purpose: the interfaces workstreams code against (PLAN M1 "Interfaces", M2a WS-C0, M3), so
they can be built in parallel. Pure types and pure validators: no I/O, no third-party imports.

Interface (import from `selfmcp_core.contracts`):
- `types` — `Effect`, `ClientFamily`, `Mode`, `CallStatus`, `EventTopic`; M2a: `Trust`
  (+ `TRUST_ORDER`), `SourceKind`, `ProviderKind`, `InstanceState`, `RunMode`, `EgressMode`,
  `AuthKind`, `InputChannel`, `DeviceKind`, `FactKey`, `FactSource`, `Applicability`
- `auth` — `Principal` v3: `principal_id` (`owner` | `guest:<uuid>`), `client_verified`,
  `verified_family` (the only family usable as a permission subject, IMP-2)
- `devices` — `DeviceView`, `DeviceFact`, `DeviceRegistry`, `ApplicabilityChecker`,
  `AppliesSpec`, `ApplicabilityResult`, `DeviceChoice` (no default), fact vocabulary
- `tools` — `ToolDef` (+ `sensitive_output`), `ToolResult` (+ `input_required`),
  `InputRequest`/`InputResponse`, `ToolProvider`, `ConnectorToolProvider`
- `dispatch` — `CallContext` (+ `device`, `can_elicit`, `input_response`), `CallOutcome`,
  `Dispatcher`, `UpstreamHealth`, `UpstreamRegistry` (`add_remote` = F7 alias)
- `connectors` — `ConnectorManifest` (structural view of WS-C1's model, no trust),
  `SourceOrigin`, `ConnectorRecord` vs `InstanceRecord`, `ConnectorRegistry.install`,
  `SetupStep`/`SetupResult`/`parse_setup_result`, `SecretSink`, `ConnectorEvent` (no
  principal), `EventCaps`, `ConnectorEvents`, `NotificationRule` (instance + type), reserved names
- `calllog` — `CallRecord` (no args), `CallLog`; `events` — `EventBus`; `profile`
- `secrets` — `SecretResolver` + errors; `outbox` — `Outbox`, `OutboxAdmin`, `Approval.from_token`
- M3 `approvals` — `ApprovalService` (`challenge`/`verify`/`consume`), `ApprovalToken`,
  `challenge_digest`; `vault` — `RPC_METHODS`, `VaultClient`, errors (vaultd RPC schema);
  `scopes` — split scopes, presets, `ToolNeeds`; `inbox` — `Inbox`, `TaintTracker`; `panel`

Decisions: ADR 0003 (M1), 0022 (M2a), 0040 (M3). Changing a contract = foundation change.
Test: `uv run pytest packages/core/tests/test_contracts.py packages/core/tests/contracts -q`.

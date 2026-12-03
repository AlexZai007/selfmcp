# contracts

Purpose: the interfaces workstreams code against (PLAN M1 "Interfaces", M2a WS-C0), so they
can be built in parallel. Pure types and pure validators: no I/O, no third-party imports.

Interface (import from `selfmcp_core.contracts`):
- `types` — `Effect`, `ClientFamily`, `Mode`, `CallStatus`, `EventTopic`; M2a: `Trust`
  (+ `TRUST_ORDER`), `SourceKind`, `ProviderKind`, `InstanceState`, `RunMode`, `EgressMode`,
  `AuthKind`, `InputChannel`, `DeviceKind`, `FactKey`, `FactSource`, `Applicability`
- `auth` — `Principal` v3: `principal_id` (`owner` | `guest:<uuid>`), `client_verified`,
  `verified_family` (the only family usable as a permission subject, IMP-2)
- `devices` — `DeviceView`, `DeviceFact`, `DeviceRegistry`, `ApplicabilityChecker`,
  `AppliesSpec`, `ApplicabilityResult`, `DeviceChoice` (no default), fact vocabulary
- `tools` — `ToolDef`, `ToolResult`, `ToolProvider` (`kind` builtin|connector; M1
  remote|runner accepted until F7 lands), `ConnectorToolProvider`
- `dispatch` — `CallContext` (+ `device` snapshot, `principal_id`), `CallOutcome`,
  `Dispatcher`, `UpstreamHealth`, `UpstreamRegistry` (`add_remote` = F7 alias)
- `connectors` — `ConnectorManifest` (structural view of WS-C1's model, no trust),
  `SourceOrigin`, `ConnectorRecord` vs `InstanceRecord`, `ConnectorRegistry.install`,
  `SetupStep`/`SetupResult`/`parse_setup_result`, `SecretSink`, `ConnectorEvent` (no
  principal), `EventCaps`, `ConnectorEvents`, `NotificationRule` (instance + type), reserved names
- `calllog` — `CallRecord` (+ `principal_id`, `client_verified`; no args), `CallLog`
- `events` — `EventBus`; `secrets` — `SecretResolver` + errors; `outbox`; `profile`

Decisions: ADR 0003 (M1), ADR 0022 (M2a). Changing a contract = WS0/WS-C0 change.
Test: `uv run pytest packages/core/tests/test_contracts.py packages/core/tests/contracts -q`.

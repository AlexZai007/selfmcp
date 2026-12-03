# 0027 — WS-C3: connector lifecycle in the server

Date: 2026-12-03. Status: accepted (done locally, not yet wired into the default module list).
Implements PLAN M2a WS-C3 (`packages/server/src/selfmcp_server/connectors/`). Touches ARCH
§4.1, §4.4, §4.5, §4.6, §4.9, §4.14. Builds on ADR 0017, 0020, 0022.

## Context
WS-C3 owns the registry, the state machine, pinning, update proposals, the review
backend, the `__setup` driver and its page, URL elicitation, re-validation of everything
the bridge sends, secret outputs, the event collector with core caps, notification rules
and `connect` quotas. WS-C1 (inference, trust) and WS-C2 (orchestrator, bridge) land in
parallel; they are consumed through small protocols in `ports.py`.

## Decisions
1. **Ports, not imports.** `DeriveTrust` is `derive_trust` with the release digest list
   already bound; `Infer` returns WS-C1 `Inference` items; `Orchestrator` is the subset the
   lifecycle drives (`install`, `start`, `stop`, `trash_volumes`, `call_reserved`).
   `register()` binds the real WS-C1 functions; tests use fakes and the WS-C4 fixture
   servers in-process.
2. **The approved manifest is stored once** (`connector.manifest_json`, owner review
   choices under `_review`), never re-read from the artifact. A second install with a
   different manifest or artifact is refused; changes are update proposals. A rebuilt
   artifact whose digest differs from the pin puts the new instance in `error` and opens a
   proposal. Trust keys anywhere in the manifest or `publisher` are rejected again here.
3. **Required input slots gate `needs_config`** whatever the auth kind (#6); the core form
   renders config properties and input slots; the connector renders nothing there.
4. **Setup page auth (M2a):** owner password + TOTP on the page itself (no panel session
   exists yet), then a server-key-signed cookie scoped to `/c/<instance>/` for 30 min with
   a CSRF token; Origin + `Sec-Fetch-Site` checked in the handler. Passkeys replace this
   in M3. Login limits: see 11.
5. **Setup sessions and "started by" notes are per process.** Valid with the single web
   worker of ADR 0016/F3; the CLI never runs setup.
6. **URL elicitation works with the SDK** (spike `test_elicitation.py`, `mcp` 2.3):
   `gate_call()` returns an `InputRequiredResult` with a URL-mode elicitation and a signed
   `requestState` (call, principal id, connection id, instance, 15 min). A foreign or
   expired state is an error even after setup finished (IMP-7). The front (WS-C6) calls
   `gate_call`; `CallContext` has no client capabilities, so the provider alone falls back
   to the plain link.
7. **Drafts are JSON files** (`<data>/connectors/drafts`, 0600) because migration 0003
   has no draft table and the CLI and web process must share them. They hold no secret
   values: model-channel values are dropped, owner-channel values become owner items first.
   Model drafts: 10/h per connection, counted from the stored drafts.
8. **Secret store stub:** one AES-GCM file under the server key implementing `SecretSink`
   with the fresh-item rule: every output write creates a new item; the item it replaces
   is kept and recorded in the store's trash (last 3 per slot, so a looping bridge cannot
   grow the file). Output slots never take an existing item. vaultd in M3.
9. **`secret_update` is exactly `{slot, value}`** (the SDK shape); any other key or a
   foreign slot rejects the message before anything is written. Values are registered with
   the scrubber only after validation and only up to 16 KB (a hostile bridge could
   otherwise make the scrubber compile megabyte regexes).
10. **Notification text** is `<instance title>: <preview>` with every URL and bare host
    defanged (`example[.]org`); sensitive previews only when the owner enabled them.

11. **Critic round (blocker + majors).**
    - *Hold marker.* A pin mismatch or a failed install records `_hold[<instance>]` on the
      connector row (outside the manifest hash). A held instance cannot run `__setup`,
      cannot leave `error` except to `installing`/`removed` (`set_state` and `activate`
      raise `UpdatePending`), and the owner gets "unavailable, an update waits" instead
      of a setup link (`provider.call`, `gate_call(held=True)`). Approval re-installs the
      held instances whose digest it approves; rejection keeps them held;
      `selfmcp connector retry-install` rebuilds. No new instance state: that would change
      the shared contract and the DB values.
    - *Setup login.* Unknown/removed instance = 404 before any check. Failures are counted
      per client IP (5/15 min) and for all clients (20/15 min), never per instance id, and
      the real verifier goes through the auth service's login window, lockout and
      hashing slots (same limits as `/authorize`).
    - *Connector text in the frame.* Manifest titles pass `check_setup_text` (refused at
      install = namespace instead; refused in an update = proposal rejected); the
      `account_label` too (dropped if refused) and it is drawn inside the dashed box.
    - Tools follow state: entering or leaving a serving state fires `on_tools_changed`;
      `list_tools` re-reads the record.
    - The bridge gateway runs one polling task per running service instance.
    - Approved updates re-check live instances (required slots/config, auth kind,
      service budget); one `__setup` restart per owner action; degradation notices go to
      the log sink; event schemas are cached per manifest hash; `update-show` prints old
      and new values before `approve-update`.

## Why
Every value that crosses from a connector or the model is re-checked in core against the
approved manifest and the caller's identity, so the bridge, the setup result and pasted
text can at worst break their own instance.

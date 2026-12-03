# 0044 — WS-Carry: relay to the AI client, runner questions, failure after a question

Date: 2026-12-03. Status: accepted. PLAN M3 "Carried from M2b"; closes the open points of
[ADR 0039](0039-m2b-integration.md) #5 and builds on [ADR 0036](0036-ws-relay-upstream-elicitation.md)
and [ADR 0040](0040-ws-m3-foundation.md) #7. Touches ARCH §4.6, §4.15, §7.3. Number taken
in parallel with the other M3 workstreams; the integrator renumbers on a clash.

## Context
M2b left every upstream question Inbox-only and three paths unwired: the relay to the
calling AI client (the provider contract could not carry it), questions from runner
connectors (nobody read the bridge's server-message stream), and a clean answer when an
upstream fails after it was told `cancel`. The foundation added the contract fields
(`ToolResult.input_required`, `CallContext.can_elicit` / `input_response`); the signature
of `ToolProvider.call` did not change.

## Decisions
1. **The relay is a field on the notice, not a different result.**
   `ElicitSession.finish` always returns the core-written Inbox notice. When exactly one
   question was filed, the client can be asked (`ctx.can_elicit`) and the policy of ADR
   0036 #6 holds (form mode, owner's own call, `first_party`/`curated`, owner toggle), it
   also sets `input_required` (framed message, form schema, signed `requestState`, item id).
   Whoever drops the field still returns the right thing: "the question is in the Inbox".
   `GatewayDispatcher.finalize` keeps the field (message and schema scrubbed, the signed
   `requestState` untouched) and drops it only with a result it replaces as too large.
2. **`mcp_front` asks; the provider accepts.** The SDK adapter passes "client declared form
   elicitation" into the call. A result with `input_required` becomes an
   `InputRequiredResult` (2026-07-28, the client retries with `inputResponses`) or an
   `elicitation/create` during the call on older connections, at most 5 questions per call,
   5 minutes per question and 10 minutes of waiting per call. The answer returns as `CallContext.input_response`;
   `ConnectorInstanceProvider.call` stores it with `accept_relayed` (same binding checks:
   signature, expiry, principal, connection, instance, trust, toggle) and makes the upstream
   call again; the session hands the answer over as for an Inbox answer.
3. **No loops.** `cancel` at the client leaves the item pending and returns the notice
   without calling the upstream. If the owner already decided in the Inbox, that decision
   stands whatever the client sent, and the call goes ahead to hand it over. A call that carried a response for an item is never
   relayed that same item again. A rejected `requestState` is an error result and nothing
   is handed over.
4. **Runner questions need a reader first.** `BridgeClient.server_messages` reads the
   bridge's `GET /mcp` stream (bounded per event). `RunnerOrchestrator` opens it before
   `initialize` and declares `elicitation: {}` (form only, 2025-06-18) only when it is
   open; it keeps reading for as long as it holds that child. If the stream is lost for
   good, the child is forgotten and initialized again on the next call (the same process
   gets a second `initialize`; servers built on the Python SDK answer it, tested; a server
   that refuses it fails the call with its error). A bridge client without the method
   keeps the M2b behaviour ("the client cannot be asked").
   **The bridge serves one stream at a time.** A new `GET /mcp` ends the older stream, which
   otherwise sat on a dead socket for up to 15 s and could take the next question with it.
   A message is put back when its write fails, and a request of the child that was
   delivered but not answered is sent again on the next stream (at most 256 kept), so a
   reconnect loses no question. The reader runs in an empty context and is closed at app
   shutdown.
5. **Which call asked.** stdio does not tie a server request to a tool call. The bridge
   tags every message of the child with the ids of the hub's requests that were waiting
   at that moment (an SSE field next to the message, `_bridge_pending` after the client).
   A question is given to a call only when exactly one tool call of that instance was
   waiting when it was asked, that call is still in flight and it has a relay session; a
   question read late (after a timeout or a reconnect) is never filed under another call.
   The bridge is untrusted: ids are only matched against this instance's own calls. A
   bridge client that reports no ids falls back to "exactly one call in flight"; otherwise it is answered at once (`decline` with no call,
   `cancel` with several) and nothing is filed. `ping` is answered; sampling, roots and any
   other request get JSON-RPC `-32601`. Every question is answered immediately, so no call
   waits on the owner.
6. **Failure after a filed question.** If the transport raises while the session is
   waiting for the owner (a filed question or a guest call), the provider returns the
   notice of point 1 instead of the error. `RemoteUpstream` does not count that failure in
   its circuit breaker and does not record it as `last_error`. A failure with no filed
   question, and cancellation, behave as before.
7. **"New Inbox question" notification.** Kind `inbox.question`, title "A connector asked
   you a question", link `/panel/inbox`, no preview: sinks never get the question, its form
   or the connector's name (ADR 0020 #24). The relay sends it in the background, so a slow
   sink does not delay the answer the upstream is waiting for; at shutdown pending ones
   get 10 s. It is sent for a relayed question too: the client may never answer. Draft `expiring`/`expired`
   kinds and `NotifyService` methods already exist; the real outbox calls them.
8. **Bot binding counts wrong codes per sender.** After 10 wrong codes a sender is ignored
   for the rest of that code's life (a later correct code from them too); other senders
   are unaffected. Only 500 wrong codes from all senders together (at least 50 accounts)
   rotate the code, which also bounds memory. Replaces "10 wrong codes rotate the code"
   (ADR 0038 #6).
9. **claude.ai eval runner is a stub with a port.** `runners/claude_web.py` fixes the runner
   contract, the turn-to-transcript mapping and the limits of an account-level connector
   (hub arm only, no per-run token). The browser driver (`WebChat`) is not written:
   selectors cannot be verified without a test account (B3), so the runner reports itself
   unavailable and the harness lists the client as skipped.

## Why
- A field on the notice keeps the safe default in every layer that does not know about
  the relay (jobs, size cap, older fronts) and needs no second result type.
- Declaring elicitation without a reader would turn "cannot be asked" into a call hanging
  until its timeout (ADR 0039 #5); tying the declaration to the open stream removes that.
- Guessing the owning call when several are in flight could file a question under the
  wrong arguments; refusing is the stricter side and costs one retry.
- A stranger who finds the bot must not be able to void the owner's code; 40 bits and ten
  minutes carry the security, per-sender limits remove the cheap denial of service.

## Not done here
- Long-running calls that became jobs: `job_status` returns the notice, never a relay.
- URL-mode questions are never relayed (ADR 0036 #6); guest questions wait for M7.
- `protect_content` and a hash-only pending bot code (ADR 0035 recommendations).
- The outbox trigger for draft `expiring`/`expired` (WS-Gateway) and the panel Inbox page
  behind `/panel/inbox` (WS-Panel).

## Tests
`packages/server/tests/gateway/test_elicit_relay_m3.py`, `connectors/test_carry_m3.py`,
`connectors/test_runner_question_m3.py` (real bridge and child process, reconnects, an SDK
child), `packages/bridge/tests`,
`mcp_front/test_relay_front_m3.py` (real HTTP, both eras),
`tests/integration/gateway/test_relay_carry_m3.py` (wired hub + dispatcher),
`connectors/telegram/tests/test_setup.py`, `packages/eval/tests/test_runner_claude_web.py`.

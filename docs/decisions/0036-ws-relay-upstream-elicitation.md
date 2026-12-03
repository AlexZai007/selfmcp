# 0036 — WS-Relay: upstream elicitation goes to the Inbox

Status: accepted (2026-12-03, M2b WS-Relay). Implements ADR 0020 #20 and ARCH §4.6
"Upstream-initiated elicitation". Code: `gateway/elicit_relay.py`.

## Context

A connector may ask *us* a question during a tool call: `elicitation/create` mid-call on
older connections, an `InputRequiredResult` on 2026-07-28 ones. ADR 0020 #20 fixed the
policy (Inbox only; relay to the AI client only for `first_party`/`curated` with an owner
toggle; never labelled as the hub). The mechanics were open: what the upstream is told
while the owner has not answered, how a later answer reaches the right call, where items
are stored before the M3 Inbox exists.

## Decision

1. **One session per upstream call.** `ElicitRelay.session(instance, tool, args, ctx)`
   gives a callback for the SDK client (both eras go through it) and
   `await finish(result)`, which must always be called.
2. **The upstream is told `cancel`, the caller gets a core-written notice.** The question
   is stored and the tool result is replaced by an `isError: false` notice with the item
   id. Upstream text (question and whatever it returned after `cancel`) never enters the
   model channel.
3. **Answers are bound to the call and used up when that call ends.** The item keeps a
   hash of instance + tool + arguments + principal + connection + the question. The
   owner's answer is handed to the upstream only when that same call is made again and the
   upstream asks the same question; the item becomes `handed` (one racing retry wins).
   `finish` then closes it: the call ended without a new question → `delivered`, answer
   wiped; the call stopped at a further question (or the Inbox was full) → back to
   `answered`, so the next retry gets it again. An upstream that asks N questions in a row
   costs N+1 rounds and the owner answers each question once. A call that never reached
   `finish` gives its answers back after 10 minutes. No arguments are stored, and core
   never re-runs a call on its own.
4. **Only an owner session answers.** `answer`/`decline`/`set_relay` take an
   `OwnerSession` (CLI on the server host now, panel session in M3); an MCP principal is
   rejected, owner or not. The one exception is point 6: `accept_relayed` stores a form
   answer that came back from the owner's own MCP connection under a signed `requestState`
   (`answered_via = client`).
5. **Questions are checked before anyone sees them.** The form subset is an allow-list of
   keys at every level (field, array `items`, `oneOf`/`anyOf` choice); limits must be
   numbers. Setup-page block list and the secret-prompt check (F18) run over every visible
   string found by a generic walk of the schema: names, titles, descriptions, defaults,
   choices and their labels. Form text is stored as sent, so a form holding a value the
   scrubber would redact is refused; the message is scrubbed. URL mode: a plain https
   link to a foreign host (host shown separately) with no credential-looking query or
   fragment key and nothing the scrubber would redact. A refused question is answered
   `decline` and listed as `refused` without its text.
   At most 20 unanswered questions per instance, checked at insert under a per-instance
   lock; a pending item's id follows from its binding hash, so two processes cannot file
   the same question twice. Unanswered questions expire 24 h after they were asked; an
   answer waits 24 h from the moment it was given.
5a. **Only the owner's own calls file questions.** A guest call is told `decline`, gets a
   notice without ids, and leaves a closed "asked during a guest call" entry without the
   upstream's text; nothing a guest triggers can be answered or count against the cap.
   Guest elicitation is designed with guest sharing (M7). Every item records who asked
   (owner or guest, the connection's cleaned display label) and the CLI shows it.
5b. **`on_new` gets ids only.** The hook for notify sinks receives `NewQuestion` (item id,
   instance id, instance title, mode), never the upstream's text, schema or link (#24).
6. **Relay to the AI client** is form mode only, for the owner's own call, when the
   derived trust is `first_party`/`curated` *and* the owner toggle is on *and* the client
   declared form elicitation. Trust is re-checked when the request is built and when the
   answer comes back, so a forced toggle row does nothing for a `community` instance. The
   message is "<instance title> asks: …". The signed `requestState` binds item, principal
   and connection for 15 minutes (IMP-7). URL-mode questions are never relayed.
7. **Storage: rows of the existing `settings` table** under `elicit_relay/item/<id>` and
   `elicit_relay/relay/<instance>`, with atomic status moves (`UPDATE … WHERE status IN`).
   No migration in M2b; the store is a protocol, so the M3 Inbox can move items to its own
   table without touching the relay.
8. **CLI:** `selfmcp inbox list|show|answer|decline|relay` (replaced by the panel in M3).

## Why

- `cancel` is the spec's "no choice made"; it is true at that moment and leaves no state
  on either side. Holding the call open would tie an owner's reaction time to a tool
  timeout and to one process.
- Binding by hash instead of re-running the call keeps arguments (possibly private) out of
  storage and keeps "who makes calls" unchanged: only the client does.
- Refusing form questions that look like secret prompts is stricter than the spec asks of
  a client, but a connector that needs a secret has the setup page for it (§4.6).
- A new table for a list the panel will redesign in M3 would be a migration to undo.

- Refusing guest-triggered questions is the smallest safe rule: an owner answering "Confirm?"
  for a call they did not make is exactly the confused-deputy case, and no guest flow
  exists before M7 to design a better one against.
- Link query keys named `code`/`user_code`/`state` are not treated as credentials: device
  and consent flows need them, and they are not the owner's secrets.

## Review fixes (independent critic, 2026-12-03)

Points 3, 4, 5, 5a and 5b above include them: schema text that skipped the checks (array
choices, `anyOf` labels), the missing "who asked", repeated answers with several
questions per call, non-numeric limits, unscrubbed schema/URL, the wide `on_new` payload,
duplicate items under concurrent filing, the answer window.

Checked locally (test database on 127.0.0.1:55432, `SELFMCP_REQUIRE_DB=1`):

```
uv run pytest packages/server/tests/gateway/test_elicit_relay.py -q   -> 80 passed
uv run pytest tests/integration/gateway -m m2b -q                     -> 4 passed
uv run ruff check <relay files> ; uv run mypy <relay files>           -> clean
```

`make ci-local` does not run these yet (see below), so its output is recorded by the
integrator in the M2b integration ADR.

## Not done here (needs shared files)

Transports do not pass the callback yet, the front does not return the relayed
`InputRequiredResult`, and the CLI group is not registered: see the WS-Relay hand-off in
the M2b integration notes. `finish` is a coroutine and must be awaited on every path
(result or error) so handed answers are closed. The PLAN M2b acceptance command needs
`packages/server/tests/gateway`, and `tools/ci_local.sh` needs `m2b` in its integration
marker.

Integration: see [ADR 0039](0039-m2b-integration.md) — the CLI group and the `remote` transport are wired; runner connectors and the relay to the AI client are not.

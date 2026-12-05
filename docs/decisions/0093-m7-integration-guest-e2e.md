# 0093 — M7 integration: argument secrets from vaultd, guest activity, `make e2e-guest`

Date: 2026-12-04, results 2026-12-05. Status: accepted (done locally). Integrates WS-Spaces
([ADR 0091](0091-ws-spaces-review-fixes.md)), WS-GuestFront + Auth
([ADR 0090](0090-ws-guest-front-auth.md), [ADR 0092](0092-guest-front-review-fixes.md)) and
WS-Panel Share ([ADR 0089](0089-ws-panel-share-screen.md)) on the M7 foundation
([ADR 0088](0088-guest-critique-resolution.md)). Touches ARCH §4.5 (deny by default),
§6 (vaultd RPC table), PLAN M7 status.

## Context
The three workstreams were built and reviewed in parallel; their review fixes already
meet on `outbox.link_id`, `job.principal_id`, the link registry and provenance marked
before a guest write. Running the acceptance scenario on the shipped image found one gap
none of them owned: a `$secret` tool argument was resolved only by the M1 `dev.env`
resolver. Nothing ever set `vault_item.bound_upstreams`, and vaultd had no way to hand an
owner item to a tool argument (`resolve_slots` answers only declared connector slots).
So the Share screen's use-only secret picker was always empty in production and a
guest's (item, tool) pair could never resolve. The Share screen's guest activity list was
also empty, because the module had no `activity()`.

## Decisions
1. **vaultd `resolve_bound(upstream_id, item, field)`** (role `app`, needs by class).
   It answers only when `upstream_id` is in the item's `bound_upstreams`. Core-created
   slot items never answer it. It shares the resolve rate limit, is audited like
   `resolve_slots`, and is not vault activity: a guest call never touches the timer
   (G15). The worker cannot call it.
2. **`VaultArgResolver`** (`selfmcp_core.vault_secrets`): with the vault module present,
   the gateway resolves argument-slot refs `<item>/<field>` (or `#`) through
   `resolve_bound`. A ref vaultd does not know falls back to the binding-checked M1
   resolver (`dev.env`, `SELFMCP_GATEWAY_SECRET_BINDINGS`). An item bound to another
   service is refused and never retried elsewhere. Header and env slots are unchanged.
3. **Binding at creation only.** `vault_add` gains `use_with: [service]` (namespaces, or
   `u_<ns>`). The caller typed the value itself, so binding it lets nothing out that the
   caller did not already hold. Binding an *existing* item to a new service would let a
   steered agent move a secret it never saw; that needs an owner approval screen and is
   not built (open item).
4. **Guest activity.** `Spaces.activity(space_id, limit)` reads guest `tool_call` rows
   (`principal_kind = guest`, `space_id`), newest first, at most 200. The memory store
   returns none (the call log is Postgres only). The Share screen picks it up through
   `ModuleAdmin` with no change of its own.
5. **`make e2e-guest`** (`mk/guest.mk`, `tests/e2e/guest/`). It runs the shipped app and
   vaultd images as a Local stack of its own (`selfmcp-e2eguest-<run>`), removed after the
   run with its own volumes only. The WS4 remote fixture is declared through
   `SELFMCP_GATEWAY_REMOTES`, the M1 path for an owner-declared service on the compose
   network; connector remotes must be public https (ADR 0033). The owner works through the
   setup API, the owner MCP endpoint and the real panel over HTTP, approving with
   authenticator codes. Choices:
   - **No sign-in on the link** (`login=off`, the owner's explicit choice on the form).
     A Local stack has no mail server; sign-in is covered by the guest_front HTTP tests
     with a local SMTP sink.
   - **The granted read tool is a draft.** A service without declared trust is untrusted
     code with network access, so every guest call to it is an owner draft (G13). The
     secret is proven by the owner approving that draft: the call runs with the value
     from `resolve_bound`, and the stored result reads `value=[redacted]`. The guest's
     `status` never shows the value.
   - **The "second Claude Code profile"** is a separate home with its own `.claude.json`,
     built from the `claude mcp add ...` line parsed off the one-time page. The guest
     client connects from that file with no owner credential.
6. **`make ci-local` stays green next to other test stands** (test harness only):
   - The Linux unit leg joins the compose.test `db` network and reaches Postgres as
     `db:5432` instead of `host.docker.internal`. Through the Docker Desktop host gateway a
     connection now and then stalled in the SSL handshake, so one random DB test per run
     failed with a 60 s timeout (three runs, three different tests; each passes alone).
     `CI_LOCAL_LINUX_NAME` renames the Linux container when another run holds the name.
   - The runners integration bed tries `10.215.77-86.0/24` in turn when another stand
     holds the default upstream subnet ("Pool overlaps"); `SELFMCP_TEST_UPSTREAM_SUBNET`
     still pins one. Other sessions' stands are never touched.

## Why
- The acceptance names a use-only secret; without decision 1 the feature works only on
  fakes. A vault-side check keeps policy in vaultd (ARCH §6), as for every other secret.
- Creation-time binding is the smallest owner surface that is safe against a steered
  agent; a panel screen for binding existing items can come later without changing 1-2.

## Results (integrated tree)
| Check | Result |
|---|---|
| `make e2e-guest` | 1 passed (121 s); own stack `selfmcp-e2eguest-<run>` removed after the run |
| `make ci-local` | all run steps green: lint, mypy (511 files), licences, static, db-check, unit native 4423 passed / 20 skipped, unit Linux 4413 passed / 30 skipped, integration 125 passed / 2 skipped (m1-m7), Telegram typecheck + tests; Windows not run (B1/B7) |
| `make fakevps-e2e` | 15 passed, on a second bed (`FAKEVPS_PROJECT`, own ports and app image tag) beside running stands |
| M7 unit tests (spaces, guest_front, panel Share, m7 contracts) | 159, all in the runs above |
| gitleaks v8.30.1 | working tree before commit: no leaks; `git` over full history after commit 00368ed: no leaks, 49 commits |

## Not done (open items, carried into PLAN)
- Binding an existing vault item to a service (owner approval screen).
- `share_link.last_network` is never written, so the Share screen has no new-network alert.
- G10 owner-side: `notes_search` takes no prefix filter inside the query (guests are
  filtered inside the query by `GuestNotes`).
- Front-matter readers (skills, devices, `applies_fields`) do not yet skip guest-marked
  paths via `ProvenanceStore.lookup`; guest writes refuse those keys at write time.
- Link tokens have no prefix (scrubbed inside `/s/<token>` only); fixed-destination
  manifest field for secret pairing; the module trusts the panel's passkey check for
  `delegation_approval`.
- One app worker: quotas, the unknown-token limiter and single-use auth codes are
  in-process.

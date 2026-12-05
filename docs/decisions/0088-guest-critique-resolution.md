# 0088 — Guest share links: security critique resolution and the M7 foundation

Date: 2026-12-04. Status: accepted (done locally). First task of PLAN M7: the security
critique of ARCH §15A ([critique-guest.md](../critique-guest.md), items G1–G30) and its
resolution, then the foundation the M7 workstreams build on (contracts, migration 0011,
fakes, marker `m7`, dependency check). Touches ARCH §5.6, §12.1, §15A, §16. Reads ADR
0004, 0018, 0020 (#26, #33), 0040, 0041, 0074, 0083.

## Context
§15A was added after the three design critiques and was never reviewed. A share link puts
a stranger's prompt-injectable agent next to the owner's data, accounts and vault, and
everything the stranger writes is later read by the owner's own agent. M7 is built by
parallel workstreams (Spaces, GuestFront, Auth, Panel; PLAN M7 "Boundaries"), so the
rules and seams land first, in one place.

## Decisions (critique items in brackets)
1. **Link token handling** [G1–G3]. 256-bit base64url token in the path, SHA-256 at rest
   (`token_hash`), never in a query string. `redact_share_path` rewrites any `/s/<seg>` to
   `/s/<link_id>` (or `/s/?`) and is applied in the structured logger, the uvicorn access
   log, the Caddy log filter and error bodies; pages under `/s/` send
   `Referrer-Policy: no-referrer`. Unknown, expired and revoked links all raise `LinkGone`
   → the same 404; unknown tokens are rate-limited per IP (10/min) before the database.
   Owner **rotate** gives a link a new token, keeping its id and guests.
2. **Expiry required** [G2]: default 30 d, maximum 180 d (`check_expiry`), renewable; the
   owner digest suggests revoking links unused for 30 d.
3. **Login by default beyond read** [G4]: `require_login` defaults on when a link grants
   notes write, file upload, thread post, any tool or any secret
   (`default_require_login`); switching it off shows a warning.
4. **Names and authors** [G5–G7]. Display names pass `safe_display_name` (ASCII
   letters/digits/space/`._-`, ≤ 40, no control or format characters, NFKC- and
   case-folded, no reserved word such as `owner`/`admin`/`selfmcp`/`system`, and never
   containing `owner`/`selfmcp`) and are always rendered behind a server prefix
   (`GUEST "<name>"`). Anonymous guests have no self-declared name in alpha: one guest per
   link, shown as the link's owner-chosen label. Authors come only from the credential
   (`author_for`, `Author`); guest git authors are `guest:<uuid> via SelfMCP
   <noreply@selfmcp.invalid>` (`commit_author_for`), no display text. One principal per
   request: the guest front ignores owner credentials, owner endpoints refuse guest
   tokens, which live in their own table `guest_token` (prefixes `smcp_gat_`/`smcp_grt_`).
5. **Guest OAuth** [G9]: a separate grant path in `server/auth/guest.py`. A `resource` of
   the form `/s/<token>` is mapped to the link id **before** anything is stored or
   logged; owner AS endpoints refuse it; guest tokens are bound to `link_id` + `guest_id`,
   access 1 h, refresh 7 d sliding, never beyond the link's expiry.
6. **Scope** [G10, G12–G15]: `SpaceService.scope_for(principal) -> SpaceScope` is the only
   decision point, read from the database on every call (no cache). `build_scope`
   intersects link perms with the space's items. Notes: canonical paths (NFC, §8.2
   validator), whole-component prefixes (`under_prefix`), owner `permissions.yaml` still
   narrows; search filters by `search_prefixes()` **in the query**, before rank and limit;
   no backlinks or link targets outside the scope; `notes_move`/`notes_revert` are not on
   the guest surface. Tools: grants are `(exposed_name, def_hash)`; a changed definition,
   non-active status or `sensitive_output` tool answers `unavailable`, the same as an
   unknown name; read effect runs, write and send become owner drafts unless delegated;
   untrusted code with egress (trust `community`/`user`/`ai`, egress ≠ `none`) drafts
   every guest call (guest calls count as tainted, §4.10). Secrets: grants are pairs
   `(vault_item_id, exposed_name)`, only for declared, upstream-bound secret slots; a
   delegated tool cannot carry a secret.
7. **Chats leave alpha guests** [G13]: chat items and `sensitive_output` tools are never
   shareable with guests in alpha; chats come with federation (beta).
8. **Vault activity** [G15]: guest calls never count as vault activity, never unlock and
   never extend an unlock; with the vault locked the guest gets "unavailable" without an
   unlock link.
9. **Files** [G11]: guest uploads are never served inline on the panel origin
   (`Content-Disposition: attachment`, `nosniff`, `CSP: sandbox`); Markdown is rendered
   with raw HTML off and sanitised; per-link quota 100 MiB, 20 MiB per file, no
   executable types; files rows carry `space_id`.
10. **Drafts** [G16, G17]: per link ≤ 5 pending and 20/day; the approve page header for a
    guest draft is server-rendered (`guest_draft_header`); notify sinks say "guest draft"
    without preview by default; revoke rejects the link's pending drafts (`outbox.link_id`).
    Delegation is per tool, needs a fresh passkey, is capped (10 sends/day) and is listed
    in the digest. Guests never approve.
11. **Provenance** [G8, G18–G20]: a property of the **path** (`note_provenance`), set by
    any guest write and kept until the owner clears it in the panel; owner-agent edits
    never clear it. Every owner-facing result with guest text (notes, search hits, thread,
    file names, display names, history lines) goes through `wrap_untrusted` (quoted,
    author, provenance, fixed notice) and taints the reading connection; notifications use
    fixed titles. Guest-written `applies_to`/`requires`/`selfmcp*` front matter is ignored;
    write sharing of profile, skills and protected paths is refused. Mentions and tasks are
    data and trigger nothing (IMP-8 extended).
12. **Logs** [G21]: link tokens and login codes are registered with the scrubber while
    alive; `auth_event` stores the link id and `email_digest` (HMAC with the log key),
    never an address; statistics carry no space or guest data.
13. **Revocation** [G22]: no scope cache; an in-process `LinkRegistry` (one worker, §5.7)
    closes open streams and cancels running guest jobs on revoke; pending guest drafts are
    rejected; expiry is checked per request. Acceptance: next call 401/404 within 1 s.
14. **Login** [G23–G25]: the mail carries an 8-digit one-time code (10 min, 5 attempts,
    single use, hashed with its flow id), typed in the browser that started the flow
    (`__Host-` cookie + OAuth `state`), so a victim's click completes nothing. Fixed mail
    template (`login_mail_text`), limits per link 5/h and 20/day, per address 3/h, per IP
    10/h, server 50/day, checked before sending; optional address/domain allow-list per
    link (`email_allowed`). A guest is per link (`guest(link_id, email_hash)`).
15. **Surface** [G27]: `GUEST_TOOLS` is a closed set (`space_overview`, `notes_search/read/
    write/list/history`, `files_list/get/upload`, `thread_read/post`, `search_tools`,
    `get_tool`, `call_tool`, `status` for the guest's own ids); `NEVER_FOR_GUESTS` and
    prefixes (`connectors_`, `vault_`, `device`, `fed_`, `deploy`) are refused by
    `on_guest_surface`.
16. **Quotas** [G26]: `LinkQuota` (1,000 calls/day, 100 MiB/day, thread 4,000 chars and
    60/h, drafts and files above). Exceeding answers `quota_exceeded` with the reset time.
17. **Export** [G29]: `space`, `space_item`, `share_link`, `guest`, `space_message`,
    `note_provenance` are exported; `guest_login`, `guest_token` never.
18. **Migration `0011_m7_spaces`** (expand-only): the eight tables above; nullable
    `tool_call.space_id`/`link_id` (filled from the principal by the front and the
    dispatcher now), `file.space_id`, `outbox.link_id`, `job.principal_id` (guests read
    only their own jobs, G14). Unique indexes only on the new, empty tables (reviewed).
19. **Dependencies**: none added. Mail goes through the existing system-mail path; Markdown
    sanitising already exists (§8.4). `uv lock --check` unchanged.
20. **Marker `m7`**; `tests/integration -m m7` in `make ci-local` and CI (exit 5 tolerated
    in CI until an M7 integration test exists).

## What each workstream consumes
| Workstream | Uses |
|---|---|
| WS-Spaces (`server/modules/spaces/**`) | `Space`, `SpaceItem`, `ShareLink`, `LinkPerms`/`from_json`, `check_expiry`, `default_require_login`, `new_link_token`/`token_hash`, `build_scope`, `SpaceService` (`scope_for`, `resolve_link`, `revoke`, `RevokeReport`), `LinkRegistry`, `Thread`/`ThreadMessage`/`author_for`/`parse_mentions`/`task_state`/`check_thread_text`, `ProvenanceStore`, `commit_author_for`, `ignored_front_matter_key`; tables `space`, `space_item`, `share_link`, `space_message`, `note_provenance`; fakes `FakeSpaceService`, `FakeThread`, `FakeProvenanceStore`, `FakeLinkRegistry` |
| WS-GuestFront (`server/guest_front/**`) | `parse_share_path`, `redact_share_path`, `LinkGone`, `GuestDenied`, `GUEST_TOOLS`/`on_guest_surface`, `SpaceScope` (`note_allowed`, `search_prefixes`, `files_allowed`, `thread_allowed`, `tool_verdict` with `CatalogFacts`, `secret_allowed`), `guest_identity_line`, `wrap_untrusted`, `LinkQuota`, `UNKNOWN_TOKEN_PER_IP_PER_MIN`; `CallRecord.space_id/link_id`; `job.principal_id`, `file.space_id`; `FakeSpaceService.guest_for(link)` |
| WS-Auth (`server/auth/guest.py`) | `GUEST_ACCESS_TTL`, `GUEST_REFRESH_TTL`, `GUEST_TOKEN_PREFIXES`, `LOGIN_*` constants and `LOGIN_MAIL_LIMITS`, `normalize_email`, `email_allowed`, `email_digest`, `new_login_code`, `code_hash`, `login_mail_text`, `LoginMailer`, `safe_display_name`; tables `guest`, `guest_login`, `guest_token`; `FakeLoginMailer` |
| WS-Panel (`server/panel/routes/share.py`) | `share_url`, `LinkPerms`/`ToolGrant`/`SecretGrant`/`PermsError`, `DEFAULT_LINK_TTL`/`MAX_LINK_TTL`, `default_require_login`, `guest_draft_header`, `ProvenanceStore.clear`, `SpaceService.revoke`, rotate; `outbox.link_id` |
| Owner surface (thread tools, notes provenance in results; in WS-Spaces) | `ThreadMessage.for_owner`, `wrap_untrusted`, `ProvenanceStore.lookup`, `GUEST_CONTENT_NOTICE` |
| All | marker `m7`; `selfmcp_core.testing.m7_fakes`; only this workstream edits `contracts/`, migrations, `pyproject.toml`, `uv.lock` |

## Not done here
Every implementation: the Postgres `SpaceService`, guest front and its Caddy route and log
filter, guest OAuth and login pages, panel Share screen, provenance wrapping in the owner's
notes/search results, thread tools, quotas, `make e2e-guest`, IMP-4/5/6/10 on the real
guest front, guest eval scenarios (B3).

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `make ci-local` | lint, mypy (494 files), licences, static (incl. expand-only), db check, unit native 4324 passed / 20 skipped, unit Linux 4314 / 30 skipped, integration 120 passed / 2 skipped, tg: green; Windows not run (B1/B7) |
| `uv run pytest packages/core/tests/contracts -k m7` (+ DB) | contracts per critique item, fakes (revoke closes streams and rejects drafts, no scope cache, rotate, provenance), 0011 upgrade from 0010 with rows kept, unique items, hash-only tokens, table policy over the real database |
| `uv lock --check` | unchanged (no new dependency) |
| gitleaks v8.30.1 `dir` over the new and changed files | no leaks |

`packages/core/tests/test_models.py` pins the M7 tables and head `0011_m7_spaces`.

# 0089 — WS-Panel: the Share screen

Date: 2026-12-04. Status: accepted (implements ADR 0088 #1-#4, #10, #11 on the owner
side). Touches ARCH §15A.2, §15A.4; packages `server` (panel).

## Context
ADR 0088 left the Share screen to WS-Panel: pick items and permissions, expiry, the
mini-prompt, list/rotate/revoke links, guest activity, clearing guest provenance and the
"Requested by GUEST" line on guest drafts. The approval contract has no share action, the
token may be shown only once, and WS-Spaces was built in parallel.

## Decisions
1. **Port, not module internals.** The panel talks to `SpacesAdmin`
   (`panel/routes/share.py`); `ModuleAdmin` adapts WS-Spaces' `SpacesModule` (slot
   `spaces`) to it and maps `SpacesError` to `PermsError`. `PanelDeps.spaces` and
   `PanelDeps.provenance` are filled from that slot. `guests`, `guest_paths` and
   `guest_origin` come from the module's `Spaces`; guest activity (`activity(space_id,
   limit)`) is not offered by the module yet, so that list stays empty until WS-Spaces
   adds it. `PanelDeps.upstreams` is the upstream registry (`services.upstreams`).
2. **Approvals reuse `connection.widen`** (a share link widens access like a connection
   preset): a link with a use-only secret needs a passkey or a code; a link with a
   delegated tool needs a passkey, and its challenge id goes to `create_link` as
   `delegation_approval`; clearing a note's guest provenance needs a passkey (as untaint).
   The target of a new link is `share:<space>:new:<digest>`, where the digest is a short
   SHA-256 of the exact grants (perms JSON, sign-in, allow-list, expiry), so the factor
   confirms what is granted, not only where. The module still only checks that a
   delegation approval id is present: checking it against a consumed approval needs the
   approvals service inside WS-Spaces and is left to it.
   A read/write/thread/plain-tool link is a plain owner POST (session, CSRF, Origin,
   Sec-Fetch-Site). Revoke, rotate and renew need no factor.
3. **Shown once.** After create or rotate the token is parked server-side for 10 minutes
   under a random key bound to the panel session; the redirect carries the key, never the
   token. The first view removes it; the token is registered with the log scrubber.
4. **Tool and secret pickers** list only active, non-`sensitive_output` catalog rows that
   are not guest tool names, not never-for-guests names and not rows of a builtin provider
   (`contracts.spaces.is_builtin_upstream`: a `builtin_*` upstream id or provider kind
   `builtin`); the module's `add_item` and `create_link` refuse the same rows. Grants pin
   the shown `def_hash`. Trust and egress come from the upstream provider, as the guest
   front reads them, else from the connector instance, else community/any (fail closed).
   Delegation is offered and accepted only for write/send tools that are not always-draft
   (untrusted code with egress); a crafted POST is refused. Secrets are offered per tool:
   the tool declares a secret slot, `contracts.spaces.free_destination` (the one G15 check
   the panel and the module share: URL/host-like argument names as whole words at any
   depth, or URI/hostname formats) is false, and the vault item is bound to its upstream.
   Granted tools and secrets are added as space items before the link; the items this
   attempt added are removed again if the module refuses the link.
5. **Defaults.** Expiry 30 days (1-180); sign-in on beyond read or with an address
   allow-list; turning it off shows the warning. Notes default to read only when the space
   has a notes item. Space titles and link labels must pass `safe_display_name`.
6. **Mini-prompts** for Claude Code, Codex and claude.ai, each ending with the growth line
   `uvx --from selfmcp-installer==<running version> selfmcp-install start --local`.
7. **Guest drafts.** The approve page of a draft whose `principal_id` is `guest:*` uses
   the summary "A guest asked for this" and shows `guest_draft_header` in its own block in
   the warning colour, above the draft details and preview (G16).
8. **Renewing an expired link rotates it.** The old token may have leaked while the link
   was dead, so the panel rotates first and then renews; the new address is shown once
   like a new link. Renewing a link that is still active keeps its address.
9. **Plain-words summary per link** (G28): who can use it (anyone with the link, or
   signed-in guests), then one line per permission and tool (reads only / without asking
   you / each call waits for your approval) and the number of use-only secrets. Last use
   is shown; per-link network alerts are not, because nothing records
   `share_link.last_network` yet and `ShareLink` does not carry it. The screen says so
   until the guest front records it.

## Why
Reusing an existing approval action keeps the contracts frozen for M7 while giving the
same human factor as other access widenings. The session-bound handoff keeps the token out
of URLs, history and logs, and the port lets the screen ship before the module is final.

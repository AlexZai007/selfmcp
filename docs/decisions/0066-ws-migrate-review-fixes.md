# 0066 — WS-Migrate + WS-Trash + device: review fixes

Date: 2026-12-04. Status: accepted (done locally, not integrated). Amends ADR 0065
(#3, #6, #7, #11, #12). Touches ARCH §13.7, §13.8, §13.9 (wording to update, below).

## Context
An independent review of ADR 0065 found one blocker (a value could be lost), three majors
(rollback not retryable, Local mode blocked by Claude Desktop, a network share read as
`C:`) and several minors. All are fixed here except where noted.

## Decisions
1. **Unique vault titles and value fingerprints.** Superseded items are titled
   `mcp/sup-<sha256(item key)[:12]>/<slot>` (item key = client + scope + name), never by
   entry name. `plan_migration` refuses two different values under one title. The ledger
   stores, per title, an HMAC-SHA256 of the value under a random per-install key
   (`vault_fps`, `fp_key`; local, owner-only, never sent). A title counts as stored only
   with the same value; a value changed since the last run becomes a new vault item. The
   backup marks a value as "moved to vault" only under that rule, and phase 10 refuses to
   remove any entry whose values the vault does not hold ("rerun the upload phase").
2. **Retryable rollback.** A client is reset (and `self` removed) only when every removed
   entry came back, or cannot ever come back (no copy in the backup: reported). A
   retryable failure (vault locked or unreachable, CLI failed, file missing) keeps
   `self`, `verified` and the names still to restore; running `rollback-clients` again
   finishes the job.
3. **Local mode and Claude Desktop.** `rewrite.applies(client, mode)`: in Local mode
   Claude Desktop is not rewritten at all (no record, every entry stays), and neither
   `complete()` nor the cleanup client gate waits for it.
4. **Recycle Bin probe fails closed.** `drive_root` maps `\\?\UNC\server\share\...` to
   `\\server\share\` and returns `None` (→ kept) for any path without a full anchor;
   there is no `C:\` fallback. When `MaxCapacity` cannot be read, only files up to
   16 MiB go. Both send2trash backends (`SHFileOperationW` without pywin32,
   `IFileOperation` + `FOFX_RECYCLEONDELETE` with it; `mcp` brings pywin32 on Windows)
   delete silently in the same cases, so the probe runs before either.
5. **Mover** runs every check through the long-path form (`os_open_path`), checks
   "gone afterwards" with `os.path.lexists` on that form, and turns an `OSError` during
   the checks into "kept" for that item; the rest of the group continues.
6. **Verification without the local clock.** Before the verify screen the installer
   snapshots the server's connections; only a `status` call on a new connection or one
   whose server-side `last_call_at` moved counts. Cursor has no server family of its own
   (`other`): connections that existed before `self` was added to Cursor do not count,
   and in Local mode only the connection of the token issued to that client counts.
   Claude Desktop is verified at account level (any claude.ai surface); accepted by
   design, since its connector lives in the account, not on the computer.
7. **A foreign `self` is never overwritten.** If a client already has a top-level `self`
   entry with another URL, phase 10 stops with a plain message (rename it, then resume).
8. **Device helper refuses redirects** (a urllib redirect would copy `Authorization` to
   the new URL); any 3xx is a failed report, logged.

## Rejected or deferred
- **Secrets in argv** (`claude mcp add --header`, `claude mcp add-json` during
  rollback): the Claude CLI takes neither from stdin or env today. Accepted and
  documented: visible in the process list to other local users for the length of the
  call. The closed-client file edit avoids it and stays available when the CLI is
  absent. Revisit when the CLI grows a stdin form.
- **Ledger dedupe by value on the server**: not needed; the fingerprint stays local.
- **Shared changes** (workspace member for `packages/device-helper`, ARCH wording,
  wiring of phases 8/10/11, HTTP `HubApi`, server endpoints) stay with the integrator
  and WS-Flow as listed in ADR 0065.

## ARCH wording for the integrator
§13.8: rollback restores entries (not whole files) and is retryable; verification uses
server timestamps and a pre-screen snapshot; Claude Desktop is skipped in Local mode and
verified at account level in Cloud mode. §13.7/§13.9: the Windows probe fails closed
(no anchor, UNC, unknown capacity).

## Found, outside this workstream
`selfmcp_core.connectors.secretscan.is_secret("API_HASH", v)` misses about 19% of random
32-hex values (the name is not a secret name; value detection is entropy-based). A real
Telegram API hash can then stay in a superseded entry's backup unredacted (owner-only)
instead of reaching the vault. Nothing is lost (rollback restores it), but core should
treat `*_HASH`, `API_ID`-adjacent names or 32-hex values as secrets.

## Results (dev Mac, 2026-12-04)
`uv run pytest packages/installer/tests/{clients,migrate,device,trash} packages/device-helper`:
185 passed, 2 skipped. `packages/installer` + helper + `tests/static`: 716 passed,
4 skipped. `ruff check packages/installer packages/device-helper` clean; `mypy` clean.
Not run: Windows (B1/B7), real Trash, `make ci-local`.

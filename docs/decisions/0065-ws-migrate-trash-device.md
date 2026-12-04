# 0065 — WS-Migrate + WS-Trash + device: migration, client rewrite, device helper, gated cleanup

Date: 2026-12-04. Status: accepted (done locally, not integrated; review fixes in ADR 0066). Implements PLAN M5 for
`installer/{migrate,clients,device}/**`, `installer/trash/**` and `packages/device-helper`.
Touches ARCH §5.5, §13.3 (phases 8, 10, 11), §13.7, §13.8, §13.9. Reads ADR 0004, 0020
(#13, #28–#30, #37), 0049, 0059, 0061, 0062.

## Context
The foundation (ADR 0061) gave `Finding`/`infer_entry`, `ClientRewrite` (order enforced),
`CleanupGroup` (gated), `UploadSummary` and the synthetic homes with `migration`,
`drafts`, `offered` and `device_facts` ground truth. This workstream builds what turns the
scanned client entries into server objects, rewrites the clients, registers the device and
cleans up locally, without deleting anything.

## Decisions
1. **One client-config reader** (`clients.configs`) for Claude Code (user + project
   scope), Claude Desktop (both Windows paths), Cursor, Codex. Its `mcp_entry` payload
   (`client`, `name`, `scope`, `entry`, `project`) is the one WS-Scan emits too, so the plan
   accepts either. Edits are parse → change → atomic replace, refused when the file
   changed since it was read.
2. **Plan** (`migrate.plan`): `draft` → connector draft; same source (catalog id, package,
   image, remote URL without query, host case-insensitive) → `duplicate`, but only when the
   later entry adds no secret and holds the same values, else its own draft; `superseded`
   → not recreated, first-party connector offered; `device_capability` → `local_mcps`
   fact; `unsupported`/`rejected` → kept. Project-scope entries are never removed.
   Windows `cmd /c` / `cmd.exe /c` is stripped before a second inference, nothing else
   (`/k`, chains, nested shells stay rejected). Both fixtures match `expected.yaml`.
3. **No value is ever lost or stored outside the vault.** Draft slots get the owner
   values from `infer`; superseded entries (for which `infer` returns no values) get their
   secret-shaped env/header/URL/arg values by name or value. Vault titles are generic
   (`mcp/<draft-id>/<slot>`; superseded items `mcp/sup-<hash of item key>/<slot>`, see
   ADR 0066 #1). Secrets go first, then drafts with `secret_refs`
   (slot → ref). `~/.selfmcp/migration.json` (owner-only) holds refs and ids only and makes
   phase 8 resumable without duplicate vault items or drafts.
4. **`device.hub.HubApi`** is the installer's seam to the server; every call takes the
   wizard's `OwnerSession`. `check_binding` refuses any token not bound to the registered
   device, a helper token whose scopes are not exactly `{device:facts}`, and a client token
   carrying `device:facts`. The helper token is requested in one place
   (`helper_install`), so "issued only by owner-auth flows" (#30) holds by construction.
5. **Device registration** happens in phase 8 after the drafts: the owner names the
   computer (no silent default), facts are names only (`os`, `os_version`, `apps`,
   `local_mcps`, `shell`), filtered by `safe_fact_value` and the closed lists; a test
   feeds them to the server's `clean_facts` and nothing is dropped.
6. **Client rewrite order** add → login → verify → remove per client. *Verify* = the hub
   shows a `status` call answered through a connection of that client's family **bound to
   this device**, made after the screen was shown (claude.ai/Desktop: an
   `account_surface` connection). Not seen → "Check again" or "Skip"; a skipped client keeps
   every entry. Claude Code only via `claude mcp add/remove`; without the CLI, and for
   Claude Desktop, the client must be closed (psutil check) before its file is edited.
   Local mode: one static token per client (`local_client`, device-bound) as an
   `Authorization` header (Codex `http_headers`); no login screen; claude.ai is skipped
   (it cannot reach 127.0.0.1).
7. **Backups and rollback.** Before a client changes, its entries are saved redacted to
   `~/.selfmcp/backups/<ts>/<client>-<n>.json`: values that went to the vault become
   `«moved to vault:<k>»` (k → ref), other secret-shaped strings `«redacted»`.
   `rollback-clients` **re-adds the removed entries** (CLI `claude mcp add-json` or an
   edit) with vault values filled in, refuses an entry still holding `«redacted»`, removes
   `self`, resets the client records and the `clients` phase. Restoring entries instead of
   whole files keeps changes the owner made after the install (ARCH §13.8 wording to update).
8. **Device helper** (`packages/device-helper`): one stdlib-only script, copied with an
   owner-only token and config to `~/.selfmcp/device-helper/`; Claude Code `SessionStart`
   hook (matcher `startup`, timeout 10 s) runs it as `"<abs uv>" run --no-project
   --python 3.12 "<script>" report` (forward slashes on Windows, Git Bash). It never
   prints to stdout (hook stdout becomes model context), always exits 0, reports at most
   every 6 h, only to `https://` or loopback `http://`. Its value rule equals core's (test).
   Codex: no hook (B3). Uninstall removes only our hook entry.
9. **Cleanup candidates** are only files the upload sent and the server confirmed:
   `UploadedFile(local_path, server_path, local_sha256, sent_sha256, server_sha256)` in
   `~/.selfmcp/upload-manifest.jsonl`. Never offered: hard excludes, project `.mcp.json`,
   client configs, `.obsidian/`, `~/.selfmcp`. Groups: one per Obsidian vault, CLAUDE.md,
   skills, agents, commands, memory, Codex AGENTS.md and skills.
10. **Gates** read phase 9 `detail.manifest_ok` and `detail.restic_verified` plus the
    backup target, and every `ClientRewrite.verified`; a `config_entries` group needs no
    backup. The disabled Trash choice is refused by `validate_answers`.
11. **Windows Recycle Bin.** `send2trash` without `pywin32` calls `SHFileOperationW` with
    `FOF_NOCONFIRMATION`, which deletes for good, silently, when the volume has no bin, when
    `NukeOnDelete` is set, or when the item exceeds `MaxCapacity`. Before every move:
    drive type fixed/removable, `SHQueryRecycleBinW` succeeds, `NukeOnDelete` off, size ≤
    `MaxCapacity` (per-volume `BitBucket` key, global fallback); otherwise kept with a
    reason. The Win32 calls sit behind `WindowsBinApi`; the rules run everywhere on a fake.
12. **Mover** rechecks each file right before moving (regular file, not excluded, SHA-256
    unchanged), requires the file to be gone afterwards, logs every outcome to
    `~/.selfmcp/trash-log.jsonl` and warns once per iCloud/OneDrive group. Long paths via
    WS-Scan's `paths.host.long_path`.
13. **No-delete lint** (`tests/trash/test_no_delete.py`, AST): no `os.remove`/`unlink`/
    `rmdir`/`rmtree`/`removedirs` in installer or helper code, `send2trash` only in
    `trash/mover.py`; allow-list `ssh/keys.py::write_private`.

## Needed shared changes (not made here)
- Root `pyproject.toml`: add `packages/device-helper` to workspace members, sources and
  root deps; `mypy_path` + `packages/device-helper/src`; installer depends on
  `selfmcp-device-helper` (`helper_source()` finds it); `uv.lock`. Then drop the
  `sys.path` line in `packages/device-helper/tests/conftest.py`. Optional: mypy overrides
  for `psutil`/`send2trash` (two local `type: ignore`s today).
- Server: owner-session installer endpoints behind `HubApi` — register device with
  `source=installer` facts, issue `helper` (reuse `devices.cli.issue_helper_token`),
  `verify` (read-only static) and `local_client` (static, family from client) tokens bound
  to the device, vault put/read, draft creation with `secret_refs`, connection list with
  device kind and last tool/time. Installer side: the HTTP `HubApi` client (WS-Flow).
- WS-Flow: phase 8 calls `migrate_and_register`; phase 10 `ClientsPhase(make_context,
  home, uv_path)`; phase 11 `CleanupPhase(groups, Mover(..., default_probe(os)))`;
  `rollback-clients` calls `rollback_clients`. Upload writes `upload-manifest.jsonl`;
  phase 9 writes `manifest_ok` / `restic_verified`.
- The curated catalog and first-party manifests must reach the installer (`load_catalog`
  takes folders): package data in the wheel or a fetch from the new server.
- Contract: `ClientRewrite.config_path` holds one path; Windows Claude Desktop has two
  (the second is recomputed from the path tables). ARCH §13.7, §13.8, §5.5 to reflect
  decisions 7, 8 and 11; PLAN Status row; Windows CI to include `packages/device-helper`.

## Results (dev Mac, 2026-12-04)
`uv run pytest packages/installer/tests/{clients,migrate,device,trash} packages/device-helper`:
174 passed, 2 skipped (Windows-fixture-only case on macOS; real Trash opt-in); same in
`python:3.12-bookworm`. Whole `packages/installer` + helper: 651 passed, 4 skipped.
`ruff check .` clean; `mypy packages` 412 files clean. Not run: Windows (B1/B7: real
Recycle Bin, ACLs, MSIX path), the real macOS Trash test, `make ci-local`.

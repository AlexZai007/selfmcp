# 0085 — WS-LocalMCP: keep on this computer or move to the server

Date: 2026-12-04. Status: accepted (implements ADR 0083 #2-#3). Touches ARCH §4.14 (5),
§5.5, §13.3 row 8, §13.5; REQ Installer; packages `core` (connectors), `installer`
(migrate, upload), `server` (devices, panel, connectors, setup_api, mcp_front).

## Context
ADR 0083 kept MCPs that drive the owner's computer in the client and made inference send
them there. Its first cut held the package words in `infer.py`, gave the owner no say,
and the panel could show a local MCP but not move it. A browser MCP such as playwright can
run headless on a server; Blender cannot.

## Decisions
1. **Data, not code.** `catalog/local-only/` holds `signals.yaml`
   (`selfmcp.placement-signals/v1`: package name parts, device options such as
   `--browser`, `--user-data-dir`, `--extension`, server options `--headless`,
   `--isolated`, description words such as `browser`, `desktop`, `screen`, a cap and a
   threshold) and known local-only packages as manifests with `placement: device`
   (`blender-mcp`, `@browsermcp/mcp`). `selfmcp_core.connectors.placement` scores an entry
   (`advise`) and loads the folder (`load_local_only`); `InferCatalog` gains `local_only`
   and `signals`. Without the data inference has no word list. The F6 grep stays green.
2. **Every inference carries `placement`** (`PlacementAdvice`: default `device|server`,
   `movable`, score, reasons in our own words, never entry values). Description words
   come from the entry's `description` and the registry snapshot. Local paths, own scripts,
   loopback URLs and catalog local-only manifests are `movable: false`; a curated
   server entry still decides by its own `placement`.
3. **`infer(..., placement="server")`** is the owner's "move to the server": the
   keep-local signals are ignored and a normal draft is built; `movable: false` entries
   stay device capabilities.
4. **Installer phase 8 asks once** (`upload.placement`, before anything is pushed): one
   choice per user-scope MCP, "Keep on this computer" / "Move to the server", the default
   and the reason shown, "move" disabled with the reason when not movable. An empty answer
   keeps every suggestion. Choices go to `~/.selfmcp/placement.json` (keys only, 0600)
   and `plan_migration(..., placement=)` applies them: `server` re-infers, `device` keeps
   a would-be draft in the client as a `local_mcps` fact. Project entries never get a
   choice.
5. **Device entries without values.** After registering the device the installer sends
   `PUT /setup/api/devices/{id}/local-mcps`: per kept fact either how it runs (command,
   args, env and header names, URL without credentials) or `{"fixed": true}`. Anything
   secret-shaped is not described (installer) and refused (server). The server keeps them
   in `<data>/devices/local_mcps.json` (0600, checked again on read).
6. **Panel Devices screen** lists each device's local tools with "Move to the server"
   (movable), "stays here" (fixed) or "paste it on Connect" (not reported). The move runs
   the stored entry through `ReviewBackend.paste(..., to_server=True)` (owner channel
   only) and lands on the normal review screen; install still needs the owner's factor.
7. **`overview` uses the same other-devices list as `search_tools`** (token claim, else the
   registry), so "only on <device>" lines appear for in-process callers too.

8. **Review fixes (same day).**
   - The owner keeps the last word on the panel's Connect paste too: a movable device
     result says "Suggested: keep it on your computer" with the reason, and the paste form
     has "Put it on the server anyway" (`to_server`), which drafts it for normal review.
   - Local paths and loopback addresses count in `--flag=value` form as well, and in any
     URL argument (`--cdp-endpoint http://localhost:9222`); loopback is `localhost`,
     `*.localhost`, `127.0.0.0/8` (also `127.1`), `0.0.0.0`, `::1`. Such entries are
     `movable: false` and are never described to the server.
   - `description_cap` must be below `threshold`: description words only confirm another
     signal. `server_options` (`--headless`, `--isolated`) count only for names listed in
     `headless_parts` (browser packages) or names with no hit, never for desktop or OS
     automation.
   - The installer asks again only about MCPs without a saved choice (a reinstall or a
     resumed install after the client config changed); saved answers are kept.
   - A move is remembered per device and entry (`_moved` in `local_mcps.json`): while its
     draft waits the row links to it and a second click opens the same draft; once
     installed the row says so; a rejected draft allows a new move. Revoking a device in
     the panel drops its entries. The installer sends an empty set too, so stale entries
     are cleared. One lock per file is shared by every store instance in the process and
     the temp file is unique.
   - `tests/static/test_no_local_only_names.py`: the deciding code (placement, infer,
     plan, server connectors module) holds none of the names in `catalog/local-only`.

## Why
- New browser and desktop MCPs appear weekly: a data file is edited without a release of
  the code, and core stays free of package names.
- A suggestion with its reason, overridable, avoids both failure modes: a browser MCP moved
  to a server where it cannot see the owner's profile, and a headless one stuck on a laptop.
- Values never leave the computer for this convenience; the owner types secrets on the
  setup page after a move, as for any paste.

## Rejected
- Asking per entry in a separate wizard phase: a new `PhaseId` changes the state schema;
  one form inside phase 8 is enough and resumes from the saved file.
- Storing entries as device facts: facts are one-token hints by design (ARCH §5.5).
- Copying secret values for a later move: the vault already holds migrated secrets of
  drafts; a kept tool's secrets stay where they are.

# 0083 — Alpha = M1-M7; federation and deploy move to beta; local-only MCPs stay in the client

Date: 2026-12-04. Status: accepted (owner decisions of 2026-12-04). Touches REQUIREMENTS
(hard requirement 1, Modules, Guest share links #6, Installer #6, Alpha scope), PLAN
(overview, Alpha gate), ARCH §4.14, §5.5, §11, §13.5, §15, §15A.5, §18, §21 O30.

## Context
1. M1-M6 are done locally. The owner wants to start using SelfMCP on his own laptop
   sooner. M8 (server-to-server federation, guest-to-federation conversion, `deploy_site`)
   was the last milestone before the alpha gate and nothing else depends on it.
2. Hard requirement 1 said "exactly one MCP in the client". Some MCPs cannot work from a
   server at all: they drive the owner's computer (a browser with the owner's profile and
   sign-ins, Blender, Figma desktop, Safari, AppleScript / macOS automation, computer use,
   local files, the owner's own local scripts). The design already kept such entries in
   the client (ARCH §5.5, §13.5, R9, R31), but REQUIREMENTS did not say so, and offline
   inference sent several of them to the server as drafts: `npx @playwright/mcp` without a
   path argument, `uvx blender-mcp`, AppleScript packages; a desktop app's own loopback
   endpoint (`http://127.0.0.1:<port>/mcp`) was "unsupported".

## Decisions
1. **Alpha = M1-M7.** M8 (federation, guest-to-federation conversion, `deploy_site`) is a
   **beta** milestone. The alpha gate drops `make e2e-fed` and `make e2e-deploy`. REQ
   "Sharing (Soul net)" and "Hosting (`deploy`)" are beta; guest share links (M7) stay in
   alpha, and the guest's "get your own SelfMCP" offer works, but converting the space into
   a federated group waits for beta (the guest keeps using the link).
2. **Local-only MCPs are a deliberate exception to "exactly one MCP".** They stay in the
   client config next to `self`; the installer never rewrites them away (it already keeps
   them, `clients/rewrite.py`). The hub records them as device capabilities
   (`local_mcps` facts of that device, ARCH §5.5), so the model on another device hears
   "only on <device>" instead of trying. Relaying a call from another device to the laptop
   (outbound connection from the device helper) is **beta**.
3. **Inference follows the exception** (`selfmcp_core.connectors.infer`):
   - a package whose name parts say it drives the computer (`playwright`, `puppeteer`,
     `selenium`, `browser`, `chrome-devtools`, `blender`, `figma-desktop`, `safari`,
     `applescript`, `osascript`, `jxa`, `macos`, `automator`, `computer-use`,
     `desktop-commander`, ...) and that the curated catalog does not know becomes
     `device_capability`; a curated entry still decides by its own `placement`;
   - a client-config entry whose URL is on loopback (`localhost`, `127.x`, `::1`) is a
     server on that computer: `device_capability`. A loopback URL **pasted** into the hub
     is still refused as private (the server cannot reach the owner's computer);
   - local paths in arguments and non-grammar commands (own scripts) were already
     `device_capability`.

## Why
- Federation and deploy are the least used parts for a single owner on one laptop and the
  largest remaining security surface (peer trust, delegated calls, public hosting).
  Moving them out shortens the path to daily use without weakening anything built.
- A server cannot see the owner's screen, browser profile or desktop apps. Moving those
  MCPs would break them; keeping them and telling every other device where they live is
  the honest form of "one hub".
- A name match errs toward "keep in the client": a false match leaves a working entry
  where it was, a miss would move it to a server where it cannot work.

## Rejected
- Dropping guest share links from alpha too: they are growth-critical in REQ, and M7 does
  not depend on M8.
- Device relay in alpha: it needs an always-on outbound channel from the device helper
  and its own approval model; beta.
- A hard-coded list of exact package names only: new browser/desktop MCPs appear weekly;
  name parts cover them, the curated catalog overrides.

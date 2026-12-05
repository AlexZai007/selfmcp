# 0098 — Panel polish: sign-in unlocks the vault, MCP wording, readable MCP pages

Date: 2026-12-05. Status: accepted. Touches ARCH §7 (panel); packages `server` (panel
routes `session`, `mcp`, `mcpinfo`, templates, strings; connectors `review`, `pkgmeta`;
notes_web manager), `core` (connectors `infer`).

## Context
Walking the live test server (principle #1: no dead ends, zero friction) the owner found:
the vault is "Locked" after every restart and the unlock form is easy to miss; Home still
says "Services" / "Connect a service"; MCP cards and pages repeat "community, not
reviewed" / "Imported from a pasted npm package; not reviewed"; the MCP page icon is a
full-width bar, a 184-tool table pushes usage 18 000 px down and the pinned version is cut
("npm:@lazyants/hetzn"); "On your devices — None recorded" although local MCPs exist; a
CSP console error on every page; the notes manager help is a paragraph.

## Decision
1. **Sign-in unlocks a locked vault** when the vault password is the sign-in password
   (flash "Signed in. The vault is unlocked too"). A password the vault refused is
   remembered in memory as a salted digest and not tried again until a restart, so
   differing passwords never use up vaultd's unlock attempts (5 per 5 min). Otherwise Home
   opens with a one-field "Unlock the vault" card at the top (also after passkey sign-in).
2. **Wording**: "MCP" / "Add MCP" everywhere in the panel strings (no "service" or
   "connector" for an upstream MCP); trust `community` reads "community" and is not shown
   on cards. MCP states: `ready` = "starts when called", `running` = "working", `error`.
3. **Descriptions**: inference writes a neutral placeholder (`npm package X.`, `Remote MCP
   server at host.`); `infer.generic_description` recognises it (and the old texts). At
   install a pasted npm/PyPI package's own registry summary replaces it (one GET, also for
   pinned versions; a failed lookup keeps the placeholder). Screens show a real
   description, else "Works with:" topics derived from the tool names
   (`mcpinfo.tool_topics`). Titles stay technical (package / host / namespace) by owner
   decision. Upstream `instructions` are not used: they are model-facing and unstored.
4. **MCP page**: order About, Actions, Usage (chart, top tools, errors), Secrets, How it
   runs; Tools last, collapsed, grouped by effect (read / write / send), 10 rows per group
   then "Show N more", with a search box (`panel.js`, works without script too). The
   digest is shown only when it is a `sha256:` hash. The icon no longer stretches.
5. **Local-only MCPs**: the MCP list reads devices' reported `local_mcps` facts (not only
   the installer's entry store). When none are known it says how they get recorded and
   gives a copyable `python3 ~/.selfmcp/device-helper/helper.py report --force`, or
   `selfmcp-install start` for a computer not set up yet.
6. **CSP**: no panel violation. The "Refused to apply a stylesheet" message appears only in
   WebKit while Playwright takes a screenshot (it injects a `<style>` to hide the caret);
   without screenshots no page reports one. CSP unchanged; live checks pass
   `caret="initial"`.
7. **Notes manager**: one-line help with a "?" toggle, "New folder" reveals its field,
   folders show their note count (visible text notes at any depth, capped at 10 000).

## Why
Each change removes a step or a confusing word without widening anything: the vault is
unlocked only with the password the vault itself checks, and the refused-password memory
protects its rate limit.

## Tests
`tests/panel/test_polish_0098.py`, `tests/connectors/test_local_parity.py` (registry
summary), `tests/notes_web/test_manager.py` (help, new folder, counts); updated wording in
panel screen tests.

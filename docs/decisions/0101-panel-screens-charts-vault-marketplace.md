# 0101 — Panel screens: dashboards with real charts, Vault as a password manager, one Share screen, Settings sub-nav, Add MCP marketplace

Date: 2026-12-05. Status: accepted. Touches ADR 0096 (Permissions), 0097/0099 (notes manager,
graph, panel layout), 0100 (MCP run settings), 0102 (Telegram, its Settings tab); package
`server` (`panel`: `charts`, `market`, routes `home`, `mcp`, `inbox`, `vault`, `connect`,
`telegram`, `advanced`, `core`, templates, strings, `panel.js`, `panel.css`;
`modules/notes_web`: `manager`, templates, strings, `notes.css`).

## Context
The owner reviewed the panel screen by screen. Home showed a list instead of a picture of
the day; the MCP page was one long form; the Inbox mixed decisions and notices; the Vault
was a table with a separate item page; the graph was a page beside Notes instead of a view
of them, and sharing a note took three screens; Settings were a row of tabs with forms in
different shapes. Adding an MCP meant knowing what to paste: there was no place to find one.

## Decision
1. **Charts are server-side SVG** (`panel/charts.py` geometry, `_chart.html` macros):
   axes from zero with round maxima, at most five ticks, one accent colour plus the error
   colour, a hidden table for every chart, light and dark from CSS tokens. `panel.js`
   adds one hover layer (crosshair, one tooltip with every series, arrow keys), built
   with DOM nodes only. No chart library, nothing inline: the CSP stays `'self'`.
2. **Home** is a dashboard: what needs the owner, KPIs with the change against the period
   before (7 or 30 days), calls per day, top MCPs, failing tools, devices online, vault and
   notes. Browser notifications moved to Settings -> Notifications.
3. **MCP** is a hub per server with tabs Overview (calls, errors, latency, results split,
   most used tools), Tools, Inbox, Access, Settings (two-column rows, danger zone), Logs.
4. **Inbox** is a decisions center: groups (drafts, questions, changes, problems, notices)
   with chips, each card saying what happens on Approve and on Reject, decided in place.
5. **Vault** follows the password-manager pattern: categories (logins, API keys and
   tokens, cards, notes, documents, SSH keys, one-time codes, made by MCPs, trash), a
   searchable list and an item pane on one screen; masked fields with Show and Copy,
   which MCPs use the item, version and dates, edit in place, delete to the trash and
   restore; a clean form per type. **The owner's Permissions also decide what the owner's
   own panel asks a factor for**: with `vault.reveal` = allow and the vault open for
   reveals, Show and Copy act at once; with `vault.write` = allow, edit and delete do.
   Otherwise the approval sheet comes first, as before. Copy fetches the value with a POST
   and writes it to the clipboard; it never lands in the page.
6. **Notes**: Files and Graph are two views switched at the top (the graph keeps its
   tree, canvas and the note opening in place on the right). One **Share** button on every
   note and folder opens one screen with the two ways (public link, people through a
   group), each saying On or Off now, with make, revoke, add and remove in place.
7. **Settings** is one page with a left sub-nav in this order: Devices & access,
   Permissions, Security, Notifications & Telegram, Activity log, Backups, Updates,
   Advanced; the sub-pages keep their URLs.
8. **Add MCP marketplace** (`panel/market.py`). Once a day the app (not the browser) pages
   the official MCP Registry (`/v0/servers?version=latest`, 0.2 s between pages), then
   adds weekly downloads from npm (bulk for unscoped names, at most 500 scoped) and PyPI
   (`pypistats.org`, at most 80 a run, 1 s apart) and GitHub stars (at most 50 a run,
   inside the unauthenticated 60/hour; `SELFMCP_MARKET_GITHUB_TOKEN` optional). Numbers a
   source did not answer keep their old value, so stars fill in over a few days. One
   snapshot (at most 6000 servers, most used first) is stored in the `settings` row
   `panel.market`; the page reads the last good one, so it works offline and a failed
   import never replaces it. One process imports at a time (advisory lock).
   `SELFMCP_MARKET=0` turns the import off. The page: Verified (our curated catalog),
   Popular, categories (keyword-derived), search, sort (most used, stars, recent), then
   the list with name, one-line description, publisher, stars, downloads, last update,
   needs a key, Verified or Community. **Add** posts an `mcpServers` snippet built from
   the `server.json` (npx/uvx/docker/remote, empty values for the keys it declares) into
   the paste flow, which asks only for the missing keys; a verified server posts its
   catalog id. Every text from a source is data (`data-v`), never wording or instructions.

## Why
- Server-side SVG gives real charts under a strict CSP with no client library to trust.
- The Vault and Share screens copy patterns owners already know (1Password/Bitwarden,
  Google Docs' Share) instead of teaching new ones.
- Making the panel follow the owner's Permissions removes the passkey for things the owner
  already said are fine, while the stricter presets keep the sheet.
- **Glama is not a source**: its API needs a key and visible per-record attribution with
  links (its terms); the official registry plus npm, PyPI and GitHub numbers are public
  and enough. Only public GET requests leave the server, nothing about the owner.
- A `settings` row instead of a new table: the snapshot is derived data, rebuilt by the
  next import, so it needs no migration (it moves with the `settings` export; a new
  server would rebuild it the next day anyway).

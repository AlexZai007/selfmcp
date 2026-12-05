# 0099 — Panel redesign: sidebar, per-device MCP access, Obsidian-style notes graph

Date: 2026-12-05. Status: accepted. Touches ARCH §5.3 (visibility), §7 (panel), §8.4
(notes web); packages `core` (contracts `auth`, `scopes`, fakes), `server` (tiering
visibility, auth service, modules `permissions` and `notes_web`, panel routes, templates,
`panel.css`, `panel.js`, strings).

## Context
The owner must know where to move the cursor without reading text. The panel grew screen
by screen: a top bar of nine links, cards of mixed weight, a 1990s-looking confirm page,
an SVG graph that drew 200 labels at once. He approved a reference sheet (neutral palette,
line icons, status as coloured dots, whitespace; Monica / Frappe CRM) and the approval
sheet with a passkey button as the style of every confirm page. He also asked for "phone:
no Telegram": access per device, not only per connection.

## Decision
1. **Information architecture.** Left sidebar: Home, Inbox (badge), MCP, Vault, Notes,
   Skills (new, read-only list of `<data>/skills`), Sharing (groups and guest links,
   public links), Settings. Settings is one area with tabs: Devices & access, Permissions,
   Activity log, Security, Backups, Updates, Advanced. Existing URLs stay canonical;
   `/panel/settings` and `/panel/sharing` redirect into their areas. `core.nav_state`
   picks the item and tab from the section and the path.
2. **One stylesheet, light and dark.** Tokens on `:root`, dark through
   `prefers-color-scheme` and `[data-theme]`; no new colours outside the tokens; icons are
   one inline SVG set (`_icons.html`). Status is a dot with a word, never a pill cloud.
   All wording stays in `strings/en.toml`; the text rule is balance: errors, their reason,
   what to do next, warnings and consequences of destructive actions stay on screen.
3. **Per-device and per-client MCP access, enforced server-side.** Modes `on`, `nosend`,
   `read`, `off` per (device | client) × MCP instance, stored in
   `<data>/panel/access.json` (0600, atomic). `AuthService.principal()` copies the
   matching rules into `Principal.upstream_modes`; `tiering.visibility.can_see` (used by
   listing, search, direct routing and dispatch) hides `off` MCPs and the tools a mode
   excludes; `view_key` includes the modes so caches never mix views. The strictest
   rule wins. Set on a device page (per device and per client), on an MCP page (per
   device) and on Connections (per client). Revoking a device or client drops its
   rules. **The owner's session is enough in both directions**: the rules only narrow
   what the owner's own devices may do, and widening back undoes the owner's own choice;
   real widening (scopes, presets) keeps its approval factor.
4. **MCP list and page.** Rows with state dot, tools, network, keys, calls this week and
   a 14-day sparkline, one primary "Add MCP". The page leads with numbers (calls, error
   rate, average time, tools), then usage, devices access, keys, network, collapsed
   tools; "what it does" and Remove sit in a side column.
5. **Confirm and install review in the approval sheet style**: request header, rows,
   Cancel and a primary "Confirm with passkey"; the authenticator code is behind "Use
   authenticator code instead" (open when no passkey exists).
6. **Notes graph** rewritten on a canvas: live force layout (grid-limited repulsion,
   springs, centring), smooth zoom to cursor, pan, drag a note, pinch; hover lights the
   neighbours and dims the rest; colour by top folder, size by link count, labels fade in
   with zoom; a left file tree and search; a click opens the note in a right panel
   (`/notes/peek/<path>`, the sanitized render), double click opens its page. Self-hosted
   JS, no CDN, no inline code: the CSP stays as it is.

## Why
Each screen now answers "what needs me" by position and colour before words. Access
per device is the owner's real model ("the phone should not send mail"); doing it in the
principal keeps one gate for listing and calling, so a hidden MCP can never be called by
name. A canvas graph scales to the 1500-note cap where SVG with labels did not.

## Not done
Drag-reorder of the sidebar, user-picked theme switch (the `[data-theme]` hook exists),
per-tool access rules.

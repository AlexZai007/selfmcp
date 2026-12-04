# tests/fixtures/home

Purpose: synthetic macOS and Windows homes for the installer (ARCH §17.2, ADR 0061):
Obsidian registry + two vaults (one iCloud; on Windows the other in OneDrive), `~/.claude`
(CLAUDE.md, 3 skills, agent, command, memory, a transcript), `.claude.json` with user and
project MCP entries, Claude Desktop (Windows: classic + MSIX), Cursor, Codex, a project
`.mcp.json`, `~/.selfmcp/install.log`, planted fake secrets, bait and specimen ID images.

Layout: `<os>/expected.yaml` (ground truth) + the tree (`macos/home/` = `HOME`,
`windows/Users/sam/` = `USERPROFILE`, `AppData/`, `OneDrive/` inside).

Templates: `{{home}}`, `{{onedrive}}`, `{{planted:<id>}}`, `{{bait:<id>}}`. Secret-shaped
values and images are **generated at materialize time** (gitleaks runs over history):
never put a real-looking secret in this tree. Every planted/bait id must be declared in
`expected.yaml` and used in the tree.

Interface: `selfmcp_installer.testing.materialize(os, dest) -> HomeFixture` (`.env` for
the path resolver, `.values`, `.truth()` for precision/recall, `.is_placeholder()`).

Owner: WS-Fixtures extends it (M5). Changing a row in `expected.yaml` changes the gate.

Test: `uv run pytest packages/installer/tests/home -q` (checks the fixture against
`expected.yaml` and the offline inference).

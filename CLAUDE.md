# SelfMCP — agent guide

One self-hosted remote MCP hub: any AI client connects to `self` and gets profile, notes, skills, upstream MCPs, messengers, vault, analytics.

## Read before working
- `docs/REQUIREMENTS.md` — scope (source of truth)
- `docs/ARCHITECTURE.md` — how it is built
- `docs/PLAN.md` — milestones and current status
- `docs/decisions/` — one file per decision (ADR), read the ones touching your module

## Rules
- English only: code, comments, docs, UI, commits.
- Keep this file short. Details go to `docs/`, not here.
- Repo is public-to-be: no personal data, IPs, domains or real secrets anywhere, including tests and fixtures.
- One module = one folder with its own README (purpose, interface, how to test, ≤30 lines).
- New decision that changes the design → new file in `docs/decisions/NNNN-title.md` (context, decision, why), and update `ARCHITECTURE.md` if it changes.
- Tests must pass before a milestone item is marked done in `PLAN.md`.
- Never delete user data in installer/migration code: local deletion = move to OS Trash.

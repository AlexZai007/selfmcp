# Contributing to SelfMCP

Thanks for helping. SelfMCP is alpha: the most valuable contributions right now are
**trying it and telling us where it broke**.

## Ways to help

| You have | Do this |
|---|---|
| 10 minutes | Star the repo, read the README, open an issue if something is unclear. |
| 30 minutes | Run the [Local quick start](docs/LOCAL-QUICKSTART.md) and report what happened (bug report template). |
| A spare VPS | Run the Cloud install and report: provider, OS, RAM, how long it took, what failed. |
| An MCP server you love | Check that pasting its config into SelfMCP works; if not, open an issue with the config (no secrets). |
| Time to code | Pick an issue labelled `good first issue` or `help wanted`, or propose a change in an issue first. |

**Security issues never go into public issues**: see [SECURITY.md](SECURITY.md).

## Development setup

Needs [uv](https://docs.astral.sh/uv/), Python 3.12 (uv installs it) and Docker for the DB and
integration tests.

```sh
make sync        # install the workspace
make test-unit   # unit tests, no Docker
make test-db     # package tests incl. Postgres (starts a throwaway database)
make ci-local    # everything CI runs: lint, mypy, licences, unit + DB + integration
make help        # all targets
```

## Before you start

Read, in this order:

1. [CLAUDE.md](CLAUDE.md) / [AGENTS.md](AGENTS.md): the short rules (for people and AI agents).
2. [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md): what is in scope. Principle #1 decides most
   arguments: using AI through `self` must feel no different from local MCPs, or like magic.
3. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and the [decision records](docs/decisions/)
   that touch the module you change.

## Rules for changes

- **English everywhere**: code, comments, docs, UI strings, commit messages.
- **One module = one folder** with its own README (purpose, interface, how to test, at most 30 lines).
- **No personal data, real IPs, real domains or real secrets anywhere**, including tests and
  fixtures. Use `203.0.113.0/24`, `*.example`, and secrets generated at test run time.
  `make secrets-scan` must stay clean.
- **A design change gets a decision record**: `docs/decisions/NNNN-title.md` (context,
  decision, why), and update `ARCHITECTURE.md` if it changes.
- **Never delete user data** in installer or migration code: a local delete moves files to the
  OS Trash.
- Tests come with the change; `make ci-local` passes before you open the pull request.
- Small, focused commits with a message that says what and why (`module: what changed`).

## Pull requests

1. Fork, branch from `main`.
2. Make the change with tests; run `make ci-local`.
3. Open the pull request with the template filled in. Link the issue.
4. A maintainer reviews; expect questions about principle #1 and the security floors.

By contributing you agree that your contribution is licensed under
[AGPL-3.0-only](LICENSE), like the rest of the project.

## Code of conduct

Be kind, assume good faith, keep it about the work. Harassment of any kind is not tolerated;
maintainers may remove comments, issues or contributors that break this.

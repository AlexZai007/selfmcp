# Going public: checklist

Checked on 2026-12-05 against `main` at the time of writing. ✅ verified, ❌ blocker or must-do,
⚠️ should do, decide or know about.

## Verified

| # | Item | Result |
|---|---|---|
| 1 | LICENSE | ✅ `LICENSE` is the full AGPL-3.0 text; README and `pyproject` say AGPL-3.0-only |
| 2 | Secrets in the full history | ✅ `gitleaks git --log-opts=--all` (8.x), with the repo's `.gitleaks.toml` and with the default rules: 74 commits, ~12.4 MB, **no leaks** |
| 3 | Personal data in the full history (`git log --all -p -G`, case-insensitive) | ✅ **0 hits** in history and in `HEAD` for: the test-server IP (dotted and dashed), the owner's other company and brand names, the owner's surname (Latin and Cyrillic spellings), first name in Cyrillic, his personal e-mail and login, `icloud.com`, his university. Commit messages: 0 hits |
| 4 | Other IP addresses in the history | ✅ only public well-known ones: Telegram data-centre ranges, 1.1.1.1 / 8.8.8.8, example.com's address, Anthropic's published range, version-like strings; everything else is in documentation ranges (203.0.113.0/24 etc.) |
| 5 | E-mail addresses in the history | ✅ only `*.example` test addresses |
| 6 | Commit metadata | ⚠️ all 78 commits: author `Alexander Zaytsev <…+AlexZai007@users.noreply.github.com>`. The real name becomes public with the repo (as on any GitHub profile); the e-mail is the GitHub no-reply one. Fine unless the owner wants a pseudonym (that would need a history rewrite) |
| 7 | Tracked secret-looking files (`.env`, `*.pem`, `*.key`, credentials) | ✅ none tracked; no such file was ever deleted from history |
| 8 | Repository size | ✅ ~20 MB tracked, largest assets are the two demo GIFs (1.4 MB, 2.4 MB) |
| 9 | Package names on PyPI | ✅ `selfmcp` and `selfmcp-installer` are **free** (404). ❌ but nothing is published (see 12) |

## Blockers and must-dos

| # | Item | State | What to do |
|---|---|---|---|
| 10 | **CI on GitHub** | ❌ 2026-12-06: the causes of the red runs are fixed (ANSI help on CI, Linux-only modules on Windows, EHLO on macOS runners, local e2e client list; commit `98dfa5f`), but **no job starts**: "recent account payments have failed or your spending limit needs to be increased" (private repo minutes). Locally: lint, mypy, unit, updater e2e pass | Make the repo public (Actions are free on public repos) or fix billing; then re-run CI on `main` and add the badge |
| 11 | **No tagged release** | ❌ ready, not cut: `make release TAG=v0.1.0-beta.1` (checks CI green + `CHANGELOG.md`) → `release.yml` publishes images, the signed feed and the GitHub Release ([RELEASING.md](../RELEASING.md), ADR 0106). Needs Actions (row 10), or `tools/release-local.sh v0.1.0-beta.1` after `gh auth refresh -s write:packages` | Cut `v0.1.0-beta.1` once CI is green |
| 12 | **Nothing on PyPI, no published images** | ❌ images: blocked by rows 10-11; after the first publish switch each GHCR package (`selfmcp-*`, `selfmcp-feed`, `mirror/*`) to **Public** once (package → Settings → Change visibility; no API). PyPI: `publish.yml` is off until the owner does the 3 steps in [RELEASING.md](../RELEASING.md#pypi-owner-once). The README AI-agents section still says `selfmcp-installer==<X.Y.Z>` | Do both before Show HN; blocks the MCP Registry and `uvx` install |
| 13 | **Discussions are off** | ❌ `.github/ISSUE_TEMPLATE/config.yml` links to Discussions | Enable Discussions (Settings → General → Features), or remove that link |
| 14 | **Private vulnerability reporting** | ❌ not available on a private repo; `SECURITY.md` points to it | Right after going public: Settings → Security → Private vulnerability reporting → Enable, or `gh api -X PUT repos/AlexZai007/selfmcp/private-vulnerability-reporting` |
| 15 | `.claude/` (agent worktrees) is untracked but **not ignored** | ⚠️ one `git add -A` away from being committed | Add `.claude/` to `.gitignore` |

## Should do on the day

| # | Item | How |
|---|---|---|
| 16 | Description and topics | `gh repo edit` command in [PITCH.md](PITCH.md) |
| 17 | Social preview | Settings → General → Social preview → upload `docs/assets/social-preview.png` (1280×640; cannot be set through the API) |
| 18 | Branch protection on `main` | Only available once public (403 now): require CI, no force-push |
| 19 | Labels | `good first issue`, `help wanted`, `mcp-compat`, `triage` (the templates use `bug`, `enhancement`, `mcp-compat`, `triage`) |
| 20 | Telemetry endpoint | README says anonymous statistics are on by default; telemetry hosting is still PLAN B8. Make sure a fresh install does not fail or hang when the endpoint does not exist yet, and say in the launch posts that it is opt-out |
| 21 | Internal docs | `docs/critique-*.md` and `docs/archive/` are internal reviews; they passed the scans and are fine to publish, but they read as raw notes. Keep (shows the process) or move under `docs/archive/` |
| 22 | Re-run the scans right before flipping visibility | `gitleaks git --redact --log-opts=--all .` and the grep list from row 3 (kept outside the repo) |

## Make it public

```sh
gh repo edit AlexZai007/selfmcp --visibility public --accept-visibility-change-consequences
```

Run it only after rows 10-15 are done or consciously accepted. The owner flips it; agents don't.

# 0028 — WS-C4: fixture connectors, templates and the mail connector

Date: 2026-12-03. Status: accepted. Touches ARCH §4.6, §4.8, §4.15; PLAN M2a WS-C4.

## Context
M2a needs installable `local` connectors that prove the core paths (setup, events, trust,
bridge, runners) with no real accounts, and a mail connector with no core code (C5).
Mail reaches its servers from an egress-`allow` runner, which has no DNS and reaches
host names only through the egress proxy (§4.8). IMAP and SMTP are not HTTP.

## Decisions
1. **Layout.** Every folder under `connectors/` is a complete connector (manifest, own
   `pyproject.toml` + `uv.lock` or `package.json` + lock, README). Not workspace members;
   `connectors/conftest.py` puts each `src` on `sys.path` so `uv run pytest connectors`
   runs from the root env (root dependency group `connectors`, WS-C0).
2. **Fixtures** (`_fixtures/*`): echo-service, multi-step-login, event-burst,
   hostile-bridge (payloads as data + a fake bridge on a Unix socket), phishing-setup
   (each variant names the rule core must apply), claims-first-party (+4 claim variants
   and a no-claim variant), needs-home-dir, postinstall-pkg (npm, dependency-free).
   Values are synthetic (`example.*`, `.test`, documentation addresses), checked by test.
3. **Import rule enforced by test:** connector code imports only the standard library,
   `selfmcp_connector_sdk`, `mcp` and its own declared dependencies; never core.
4. **Mail transport security:** IMAP implicit TLS only (aioimaplib has no STARTTLS);
   SMTP `ssl` or `starttls`; no plain text; certificates always verified. A server that
   does not offer STARTTLS is refused, not downgraded (tested).
5. **Egress through the proxy:** with `HTTPS_PROXY` set the connector opens an HTTP
   `CONNECT host:port` tunnel itself and runs TLS inside it against the real host name.
   No DNS is needed in the runner; the proxy enforces the allow-list (tested with an
   in-test proxy that refuses unlisted targets).
6. **Presets do not supply hosts.** Egress is `{config.imap_host}`, `{config.smtp_host}`,
   so both hosts stay required config: each instance reaches exactly its own servers and
   a host change is a reviewed egress change. `providers.yaml` fills ports and SMTP TLS
   mode, checks that typed hosts belong to the chosen provider, and gates OAuth.
7. **Auth:** `api_key` (`app_password` slot) works now. OAuth alternatives for Gmail and
   Outlook are declared (`token_slot: oauth_token`, selected only when
   `config.auth_method = oauth`); the connector already speaks XOAUTH2, the flow is M3
   (token delivery: #11).
   `__setup` never asks for a secret: it verifies the login and returns the account label.
8. **Reads have no side effects:** `EXAMINE` + `BODY.PEEK`; reading never sets `\Seen`.
   `draft` and `send` are unlisted in `effects` (= `send`, owner-approved draft).
9. **Events:** polling (default 60 s, 15–3600), not IDLE, in M2a. First poll and any
   UIDVALIDITY change only record a baseline; at most 50 events per poll; the volume
   holds UIDVALIDITY + last UID only. Emits are paced at 10/s (half the 20/s per-instance
   cap, ARCH §4.9, ADR 0020 #23); a bridge refusal is retried 3 times with backoff, and if
   it still fails the last UID stops before that message, so it is emitted next poll. An
   event core cannot take (too large) is counted and skipped. The polling loop never ends
   on an error (IMAP aborts, timeouts, TLS, unexpected ones -> `degraded` + backoff), and
   `__health` reports `degraded` / `watcher stopped` if the task ever ends.
10. **GreenMail tests** start GreenMail 2.1.3 pinned by digest with a fresh certificate
   for `localhost` made by the image's own `keytool`, so the verified TLS path is what
   is tested. No pull unless `SELFMCP_GREENMAIL_PULL=1`; skip without Docker or image,
   fail with `SELFMCP_REQUIRE_GREENMAIL=1`.

11. **OAuth token delivery.** Access tokens expire in about an hour and a running service
   container cannot get new env. The `oauth_token` slot is `inject: file`
   (`/run/secrets/oauth_token`); the connector re-reads it on every IMAP/SMTP connect.
   Contract for core (M3, WS-C3 orchestrator): on refresh, rewrite that tmpfs file
   atomically (write + rename); restarting the instance is the fallback. The env value
   `MAIL_OAUTH_TOKEN` stays for tests and manual runs only.
12. **Secret slots vs. auth alternatives (gap, WS-C1 handoff).** Both slots are
   `required: false` because the schema cannot bind a slot to one `auth[]` alternative:
   making `app_password` required would force OAuth users to type one. So the `api_key`
   form can be saved without the app password (the instance then reports
   `auth_required` at `__setup`/`__health`), and the core-managed `oauth_token` slot may be
   shown in that form. Needed in the schema: `auth[].slots: [...]` (or `when` on a slot)
   and a `managed: true` flag for token slots; then `app_password` becomes required for
   the `api_key` alternative.
13. **Untrusted mail content is parsed in bounded, linear time and off the event loop.**
   HTML is cut to 400 000 characters and reduced to text in one forward scan
   (`html.parser` is not used: it is quadratic on unterminated markup); `read` and
   `attachment` parse in `asyncio.to_thread`. A 1 MB hostile body parses in well under 1 s
   (tested).
14. **Non-ASCII search** sends `CHARSET UTF-8` and each non-ASCII criterion as a
   synchronizing literal `{n}` (RFC 3501 §4.3), never 8-bit bytes in a quoted string.
   aioimaplib sends literals only for APPEND, so the connector's protocol subclass writes
   the literal parts on each `+` continuation. Tested against GreenMail on a body (TEXT)
   search; Cyrillic subject matching on real servers (Yandex, Mail.ru) stays unproven
   until M3 runs against real accounts.
15. **`supersedes` deferred.** ARCH §4.15 expects first-party mail to supersede
   third-party mail MCPs; the manifest has no `supersedes` entries yet. They are filled
   from the curated catalog in M4 (open item).

## Why
Fixtures as complete connectors exercise the same install path as real ones. Tunnelling
in the connector keeps core free of mail code and the runner free of DNS. Typed hosts
keep egress per instance exact. Polling is simple and enough for alpha; IDLE can be
added inside the connector later without any contract change.

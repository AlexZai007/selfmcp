# mail connector

Purpose: first-party mail (ARCH §4.15, ADR 0028). One instance per mailbox
(`instances: multiple`), service mode: polls the watched folder and emits `mail.received`.
Imports only `selfmcp_connector_sdk`, `mcp`, `aioimaplib`, `aiosmtplib`, `pyyaml`.

Interface:
- Config: `provider` preset (`providers.yaml`: ports, SMTP TLS mode, host check, OAuth
  support) or `custom`; `email`, `imap_host`, `smtp_host` always typed (they are the
  egress allow-list `{config.imap_host}`, `{config.smtp_host}`).
- Auth: `api_key` = slot `app_password` (env `MAIL_PASSWORD`); OAuth alternatives for
  Gmail/Outlook declared with `token_slot: oauth_token` (file slot, re-read on every
  connect so refreshes reach a running instance; XOAUTH2 ready; the flow is M3).
- Tools: `search`, `read`, `attachment`, `mailboxes` (read; EXAMINE + BODY.PEEK, never
  marks mail seen); `draft` / `send` (effect `send`: owner-approved draft, then SMTP).
  Reserved: `__setup` (verifies login, returns the account label), `__health`.
- Transport security: IMAP implicit TLS only; SMTP `ssl` or `starttls`, never plain;
  certificates always verified. With `HTTPS_PROXY` set (egress `allow`, no DNS) both
  go through an HTTP CONNECT tunnel to the egress proxy.
- Events: paced at 10/s (cap 20/s), refused emits retried, never lost; the poll loop
  survives any error and `__health` shows `degraded`.
- Volume `state`: UIDVALIDITY + last UID per folder only (no content, no secrets).

Test (GreenMail 2.1.3 pinned by digest, started per session; skips without Docker or the
image, `SELFMCP_GREENMAIL_PULL=1` pulls it, `SELFMCP_REQUIRE_GREENMAIL=1` fails instead):
`uv run pytest connectors/mail -q`.

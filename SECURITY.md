# Security policy

SelfMCP holds the things you trust it with most: your notes, your MCP credentials, your
passwords and your messenger sessions. Security reports get priority over everything else.

## Supported versions

SelfMCP is **alpha** and has no published release yet. Fixes land on `main`; once releases
exist, only the latest release is supported.

| Version | Supported |
|---|---|
| `main` | yes |
| anything else | no |

## Reporting a vulnerability

**Please do not open a public issue, discussion or pull request for a vulnerability.**

Report it privately through GitHub:

1. Open the repository's **Security** tab.
2. Click **Report a vulnerability** (GitHub private vulnerability reporting).
3. Describe what you found, how to reproduce it, and what an attacker gains.

What to expect:

- an acknowledgement within **3 days**;
- a first assessment (confirmed / not a vulnerability / need more info) within **7 days**;
- a fix or a mitigation plan for confirmed issues, coordinated with you before anything is
  published; a GitHub Security Advisory with credit to you, unless you prefer to stay anonymous.

Please give us a reasonable time to fix the issue before you disclose it (we suggest 90 days,
less if it is already being exploited).

## Scope

In scope: everything in this repository, for example

- the MCP front, OAuth 2.1 sign-in, per-client tokens and per-device access rules;
- `vaultd` (key handling, unlock, re-lock, value scrubbing) and the "use a secret without
  seeing it" injection path;
- the orchestrator and MCP runners (container isolation, network policy, `docker.sock` access);
- guest share links and public note links (scope escapes, token leaks);
- the installer (SSH handling, provisioning, migration of local secrets, client config rewrite);
- the panel (XSS, CSRF, approval bypass), update and backup signing.

Out of scope: vulnerabilities in third-party MCP servers you install through SelfMCP (report
those upstream; but tell us if SelfMCP makes them worse), issues that need a compromised
server root account, and missing hardening on a server you configured yourself.

## Safe harbour

Good-faith research on **your own** SelfMCP install is welcome. Do not test against servers
you do not own, do not access other people's data, and do not run denial-of-service tests
against anyone's infrastructure.

## Design notes

How the security model works, in short: [README](README.md#security-model-in-short). In
depth: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and the decision records in
[docs/decisions/](docs/decisions/).

# 0002 — Answers to the open owner questions (alpha)

Date: 2026-12-03. Context: ARCHITECTURE v2 left 7 questions for the product owner. The owner delegated forks to the lead agent overnight; these are the defaults taken. The owner may override any of them.

| # | Question | Decision | Why |
|---|---|---|---|
| 1 | Service credentials (Telegram session, mail app passwords, upstream tokens) | Encrypted with a **server key**, survive reboot. Personal secrets (passwords, cards, documents) stay behind the master password. | Otherwise every reboot silently stops Telegram/mail until unlock. |
| 2 | Absolute unlock limit on top of 7 days inactivity | **On, 30 days** by default, configurable. | Background jobs must not keep the vault open forever. |
| 3 | Notes after migration | **Server is primary**; Obsidian optional as a git clone (Obsidian Git). | Single source of truth, history and rollback. |
| 4 | Anonymous statistics | Stays **on by default** (owner decision 2026-12-02). Alpha ships the client side only; no collector is hosted until the project has infra, so nothing is sent while the endpoint is unset. | No infra yet; avoids sending data nowhere. |
| 5 | Factors | One account password + passkey by default; separate vault master password in advanced mode. | Simpler for non-technical users. |
| 6 | Names and signing | GitHub under the owner's account, PyPI name `selfmcp` (availability checked before publish). Offline signing key decided before the first public release. | Repo stays private until the alpha test. |
| 7 | Test infra budget | No spend in M1: local fake VPS, Claude Code CLI already on the dev machine; Codex CLI and a rented VPS / Windows VM requested from the owner when needed. | Spending money needs the owner. |

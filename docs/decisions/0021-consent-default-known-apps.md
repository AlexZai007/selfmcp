# 0021 — Consent default: full assistant for known official apps

Date: 2026-12-03. Amends ARCH §22 D9 (ADR 0020, critique item #27).

The requirement says a client "immediately gets" everything. Read-only pre-selected for every connection breaks that promise for the owner's main clients.

Decision: the consent screen pre-selects **Full assistant** for connections identified as known official apps (Claude Code, claude.ai, Codex) **when the owner is logged in with a passkey**, and **Read-only** for everything else. The default is a setting. Sends still need human approval in every case, so the risk added is small. Owner may override (B9).

# 0018 — Call context, devices and anti-impersonation (design of ADR 0004)

Date: 2026-12-03. Status: accepted as design (ARCHITECTURE v3 §5.5–5.7, §8.5, §9). Amended by [ADR 0020](0020-critique-v3-resolution.md). Touches contracts `auth.py`, `dispatch.py`, `calllog.py`; notes permissions; overview.

## Context
ADR 0004 (owner) requires principal + device + client on every call, registered devices with facts, applicability of notes and skills, and hard rules against impersonation. M1 kept `device_id` on `Principal` and `CallRecord`, but: there is no `principal_id`; the client family of a DCR client with loopback redirects is guessed from its self-chosen `client_name`; notes permission rules match `client_family` **and** `client_label` (which defaults to the client-chosen name), so an unverified client calling itself "Claude Code" matches `write: [claude-code]` rules once the owner consents to it; `overview` says only "registered device". The MCP spec also says servers MUST NOT rely on client-provided identification (ARCH F20).

## Decisions
1. `Principal` gains `principal_id` (`owner` | `guest:<uuid>`) and `client_verified`; `CallContext` gains a `device` snapshot (record + facts). Labels are display data only.
2. **Permission subjects** are principal ids, connection ids, device names and verified client families. Unverified families stay usable for UX (budgets, default mode).
3. **Devices** (`device`, `device_fact`) are created only with an owner authentication event: OAuth consent device picker, server CLI, installer wizard. Cloud surfaces are devices without local capabilities. One token family per device × client.
4. **Facts** are names from a vocabulary, reported by installer, the optional device helper (own token, scope `device:facts`, own device only) or the owner. They are hints: they never grant anything.
5. **Applicability** via front matter `applies_to` / `requires` on notes and skills; results are flagged and ranked, not hidden, unless the owner opts a skill into "hide".
6. **Local-only capabilities** are shown as "available on <device>" and refuse with a clear error elsewhere; device relay is post-alpha.
7. **Anti-impersonation rules IMP-1…IMP-10** (ARCH §5.6) are MUST requirements with named tests in `tests/security` and `tests/integration`; the M2 exit requires them all.
8. **One app worker in alpha** with a startup guard; jobs interrupted by restarts are marked `interrupted` (closes the M1 "in-process sessions" finding without a session store).

## Why
Identity has to come from the credential alone, or every other control (scopes, notes permissions, approvals, guest scoping) can be talked around. Flag-not-hide keeps untrusted facts from becoming a way to hide the owner's own content, while still telling the model on the wrong device not to follow device-specific steps.

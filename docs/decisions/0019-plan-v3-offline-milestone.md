# 0019 — PLAN v3: an offline milestone next, owner-blocked items split out

Date: 2026-12-03. Status: accepted. Amended by [ADR 0020](0020-critique-v3-resolution.md). Touches PLAN.md (milestone order, Status), ARCH §18.

## Context
M1 is integrated and green locally (ADR 0016) but its exit needs things only the owner can provide: a GitHub push for CI, a rented VPS and real clients for WS-V, model runs on the owner's accounts for eval, a Codex install. ADR 0003/0004 also change M2–M4 scope. The next milestone should be buildable overnight by agents with no money, accounts or pushes.

## Decisions
1. New **M2 "Connectors + identity (offline)"**: connector manifest, `server.json` mapping, inference, orchestrator/bridge/runners, lifecycle, setup protocol, events, first-party mail (GreenMail) and Telegram (mocked MTProto) connectors, fixture connectors, devices + applicability + overview, the impersonation suite, and all open M1 fixes. It starts with an independent critique of ARCH v3 §4–§5 (required by ADR 0003).
2. Old M2 (vault, approvals, panel) becomes **M3**; old M3 remainder (curated catalog content, embedder) and old M4 (skills, profile, files, viewer, git sync) become **M4**, plus live Telegram/mail. M5–M8 keep their numbers.
3. PLAN gets a **"Blocked on the owner"** table; milestone exits list owner-blocked checks separately, so "done locally" and "done" are not confused.
4. Until CI can run, `make ci-local` reproduces the CI jobs on the dev machine (macOS native + Linux container); a milestone item may be marked "done locally" only with that output recorded.

## Why
The riskiest remaining design (connectors, identity) needs no external accounts to build and test, while the externally blocked items do not block it. Separating the two lists keeps the status honest.

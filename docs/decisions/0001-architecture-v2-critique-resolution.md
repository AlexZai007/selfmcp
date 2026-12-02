# 0001 — Architecture v2: resolution of the three design critiques

Date: 2026-12-02. Status: accepted.

## Context
Draft v1 of ARCHITECTURE.md was reviewed by three adversarial critiques (security, model UX, ops/installer). They raised blockers around self-approvable confirmations, non-send exfiltration, instruction delivery to clients, long-running calls, agent-driven installs and the 2 GB RAM budget.

## Decision
ARCHITECTURE.md v2 adopts the per-item decisions in its §21 and the requirement deviations in §22 (D1–D7). Build order and the M1 vertical slice are in PLAN.md. v1 is kept in `docs/archive/ARCHITECTURE-v1.md`.

## Why
Each blocker either breaks a hard requirement (server-side send confirmation, "must not make the model dumber", one-line install) or makes the alpha untestable. Scope (federation, deploy, Windows) is kept; it is ordered so it cannot block the rest.

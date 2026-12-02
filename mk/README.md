# mk/

Make fragments included by the root `Makefile` (`-include mk/*.mk`).

- Purpose: let each workstream add targets (`fakevps-up`, `fakevps-e2e`, `local-up`,
  `local-smoke`, ...) without editing the shared `Makefile`.
- Interface: one file per area, e.g. `mk/fakevps.mk`; declare `.PHONY` and a `## help`
  comment on each target so `make help` lists it.
- Test: `make help` shows the new targets.

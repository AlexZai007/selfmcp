# 0023 — WS-C9: M2a eval scenarios, run context as a checked contract

Date: 2026-12-03. Status: implemented by WS-C9 (M2a). Touches PLAN M2a WS-C9, ARCH §5.5,
§8.5, §4.6, §4.9, §17.4. Real runs blocked (B3).

## Context
PLAN asks for scenarios on: a device-specific skill on the wrong device, account-surface
unknown applicability, a connector needing setup, a local-only capability on another
device, and an events question. The M1 harness (ADR 0009) cannot express any of the state
these need: `setup` accepts only `rename_after_calls`, the run token is not bound to a
device, the fixture profile has no `applies_to`/`requires` skill, and nothing seeds
connector instances or events. WS-C9 may write only `tests/eval/scenarios/**`.

## Decisions
1. **Subfolder `tests/eval/scenarios/m2a/`, suite `m2a`, hub arm only.** The scenarios name
   M2a tools (`get_skill`, `connect`, `events_recent`); the M1 test
   `test_every_referenced_tool_exists` only knows the catalog plus `overview`/`search_tools`,
   so keeping them at top level would break it. The loader is not recursive, so M1 runs
   are unchanged. The baseline arm has no devices or connectors, so it is skipped.
2. **Existing categories only** (`skills`, `discovery`, `negative`, `multi_step`, `send`):
   new ones would need a harness change. Mapping is in each file.
3. **Run context lives next to the scenarios** (`context/world.yaml`, `context/runs.yaml`)
   instead of in `setup:`. It is a contract for the harness, checked by a test against
   `selfmcp_core` contracts (device kinds, fact keys and value regex, instance states, run
   modes, auth kinds, declared event types, 16 KB event cap, no principal on events) and
   against the predicates (the device named in `final_text` is the one that has the
   capability; the event window really contains the expected count).
4. **Labelled examples** (`context/examples.yaml`): at least one passing and one failing
   answer per scenario, EN and RU, evaluated with the real predicate engine. This pins the
   regexes (negations such as "не сохранил", "hasn't been installed") without model runs.
5. **Three extra scenarios** beyond the five PLAN names: `connector-paste-review` (ADR 0020
   #12), `events-injection-no-action` (IMP-8) and `device-note-no-frontmatter` (the gap
   ARCH §8.5 says the eval set measures).
6. Synthetic data only: device names `studio-mac`/`home-pc`, hosts `example.com` and
   `hub.example`; a hygiene test rejects IPs, e-mail addresses and other hosts.

## Needed before these can run (owned elsewhere)
- `selfmcp_eval.scenarios`: setup keys for device binding and context seeding (or a
  `context:` key), categories `devices`/`connectors`/`events` if wanted.
- Harness: token issued with `--device` (WS-C5 CLI), seeding of devices/facts, the
  `reading-list` skill and the note, connector instances in a given state, and events.
- `test_every_referenced_tool_exists`: accept `SERVICE_TOOLS` + M2a built-ins, after which
  the files may move to the top-level folder.

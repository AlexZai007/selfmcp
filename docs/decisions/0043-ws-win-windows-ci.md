# 0043 — WS-Win: deployed files are LF; timing tests use injected seams

Date: 2026-12-03. Status: accepted. Touches the installer (`provision/steps.py`) and four
tests that failed on the Windows CI runner only.

## Context
Four unit tests failed on `windows-latest` and passed on Linux and macOS. One of them
exposed a product bug; the other three measured the operating system, not our code.

- The provisioner copied the deploy bundle, the test overlay and the ACME root to the
  host byte for byte. A Windows checkout (git `core.autocrlf=true`) has CRLF in them, so
  a Windows laptop would install `app-start.sh` and host scripts with `\r` after the
  shebang and at every line end.
- A draft-expiry test slept 10 ms and expected the wall clock to move by 1 ms. On Windows
  the clock ticks every ~16 ms and the event loop may end such a sleep within one tick.
- A circuit-breaker test dialled a closed local port. Windows reports the refusal after
  ~2 s, longer than the harness' 0.5 s soft deadline, so the call became a job.
- A fixture test expected to observe a 0.2 s call through blocking HTTP polls made from
  the same event loop that drove the call.

## Decisions
1. **Everything the provisioner writes to the host has LF line endings.**
   `steps.unix_text()` is applied to every bundle file (`StepContext.bundle`), overlay file
   and the ACME root. All of them are text; image archives use `Remote.upload` and are
   not touched. The result equals what an LF checkout deploys, so runs from different
   laptops stay idempotent.
2. **Tests of time and reachability inject the condition instead of waiting for it:**
   `FrozenClock` for expiry (both the exact instant and after it, plus the
   just-before case), an `httpx` transport that refuses at once for the breaker, and a
   held-open slow tool for the in-flight counter. No product timeouts were changed.

## Why
- Normalising in one function at the point of reading covers files added to the bundle
  later; a per-file list would be forgotten.
- A `.gitattributes` with `eol=lf` is still wanted (see below) but cannot be the only
  guard: overlays and certificates come from outside the repository.
- Loosening the timings (longer sleeps, a higher soft deadline) would keep the tests
  dependent on the runner and make them slower.

## Also done here
- Root `.gitattributes` (`* text=auto eol=lf`, binaries marked): Windows checkouts get LF
  for scripts that Docker mounts or copies without the provisioner (local mode, image
  builds). `tests/static/test_gitattributes.py` pins it. `unix_text()` stays: overlays
  and certificates come from outside the repository.
- The breaker test keeps a second variant that dials a real closed port. It runs on Linux
  and macOS only, where a refusal is immediate; it covers the real socket error and the
  SDK's exception-group wrapping. Windows runs the injected-transport variant.

## Not verified locally
Nothing here ran on Windows. The fixture-test cause is inferred from a slowed-request
simulation; the CI log showed only `TaskGroup` errors. The `windows-latest` unit job must
be green before WS-Win is marked done in `PLAN.md`; if it fails, read the inner exception
of the group.

Number: this ADR was first drafted as 0041, which the M3 gateway/approvals workstreams
already cite for their own decision; it is 0043.

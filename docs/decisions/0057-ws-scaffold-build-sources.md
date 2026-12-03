# 0057 — WS-Scaffold+Build: AI-scaffold tools, connector push, Dockerfile builds, third-party OCI, vendored real packages

Date: 2026-12-04. Status: accepted (done locally, not integrated). Implements the
WS-Scaffold and WS-Sources parts of PLAN M4. Reads ADR 0003, 0004, 0020 (#9, #14, #15,
#36, #38), 0029, 0032, 0049, 0050, 0052. Touches ARCH §4.4, §4.8, §4.14 items 3-4.

## Context
ADR 0050 fixed the seams (`contracts.scaffold`, tables `scaffold_project`,
`scaffold_test_run`, `oci_registry_allow`, approvals `connector.build`/`registry.allow`,
Inbox `scaffold.install`, `M4_LAUNCHERS` in inference). This workstream fills them.
Constraints: no network at test time, no paid calls, real package downloads only by the
owner (ADR 0050 "Not done"), live accounts blocked (B5).

## Decisions
1. **Scaffold projects are git repos** under `<data>/connectors/user/<name>` (notes git
   wrapper: hooks off, no user config), created from `connectors/_templates/<language>`
   renamed to the project (Python copies vendor the connector SDK under `src/` and use the
   template's hash-pinned `requirements.txt`; Node copies keep `package-lock.json`). Paths
   pass the contract validator and the notes path validator; 256 KiB/file, 5 MiB/200
   files; the model cannot write a Dockerfile, `.npmrc`, `setup.py`, `binding.gyp`, npm
   install hooks, a non-`local` source, `build: dockerfile`, `install_scripts` or `trust`.
2. **`connectors_test` runs in the orchestrator's `/sandbox`**: one-shot container from
   `selfmcp-scaffold-{python,node}` (the runner + the template's locked dependencies baked
   in at image build time), network `none` and `NetworkDisabled`, uid 10001, cap drop ALL,
   256 MB, 120 s, pids 256; the project goes in as a re-packed tarball (regular files only,
   no `..`, 400 files/6 MiB). Quota 10 runs/h per connection, counted in
   `scaffold_test_run` (survives restarts; the check and the run start are one step).
3. **Install is two approvals, on purpose.** `connectors_install` is `send`, so the gateway
   makes it an outbox draft (and under taint the three `write` tools draft too, M3
   `gateway.taint`). Approving the draft only freezes the head commit as a `local` tarball
   and files an **install review** (full diff since the last approved commit, manifest,
   effects, egress, files); the owner then approves the review with a fresh
   `connector.install` factor. The registry installs with origin `ai` (trust `ai`), or files
   an update proposal if the connector exists. The model never reaches the second step.
4. **`selfmcp connector push <dir>`** packs the folder like the server does (no `.git`,
   `node_modules`, caches, symlinks; ≤ 20 MB) and POSTs it to `/api/connectors/push` with
   an owner token holding `connectors:write`; it lands in the same review queue with origin
   `upload` (trust `user`), install scripts shown as a review item.
5. **Dockerfile builds**: `build: dockerfile` without approval only fetches the source and
   returns the Dockerfile + its sha256 (the owner reads it). The approval target is
   `<connector>:<context sha256>:<dockerfile sha256>`; the orchestrator rebuilds only if the
   fetched Dockerfile still has that digest. The build is a separate one-shot **rootless
   BuildKit** container (`moby/buildkit:*-rootless` pinned by digest, uid 1000, caps only
   SETUID/SETGID, seccomp/AppArmor unconfined for its user namespace, 1 GB, 900 s), context
   read-only, egress only to the build's registry hosts through the egress proxy (operator
   `install_hosts` or owner-approved registries), output a `docker` tarball loaded into the
   engine and pinned by image id. The image must carry the runner-base label (the bridge).
   Never for trust `ai` (refused in the app and in the orchestrator). Dev/test CLI profiles
   may build without a factor (`build_approval = dev-unverified`).
6. **Third-party OCI registries** need `registry.allow` (target = host); approved hosts live
   in `oci_registry_allow` and are passed as `approved_registries`; `ghcr.io` stays the
   default. Docker Hub images need an explicit host as well.
7. **Real packages (#9) run from the curated locks.** The ten curated entries (ADR 0052)
   are the "10 popular packages". `tests/integration/scaffold/vendor_real.py fetch`
   (owner-run, network) downloads exactly what each resolved lock pins (npm integrity,
   wheel sha256; CPython 3.12 Linux x86_64 + aarch64 wheels) into git-ignored
   `build/vendor-real/`; roots must be permissive (MIT, Apache-2.0, BSD, ISC, PSF, ...),
   dependencies must not be GPL/AGPL/SSPL/non-free. `publish` (offline) pushes the cache
   into verdaccio/pypiserver. The test installs each entry with its lock (`npm ci` /
   `uv pip --require-hashes`, no scripts, egress = the local registry), runs it under
   160 MB and compares `tools/list` with the catalog record. The same path is proven on a
   synthetic two-package tree that needs no download.

## Review fixes (independent critic, 2026-12-04)
8. **Trust never rises through an update.** `connectors_scaffold` refuses a name equal to
   an installed connector id or a curated catalog id. The registry installer files an
   update proposal only onto a `local` connector whose trust equals the review's derived
   trust (`ai` for scaffold, `user` for push); anything else is refused (`exists`), so
   `decide_update` (which keeps the old trust) never runs AI or pushed code as
   `curated`/`user`.
9. **Effects are a separate owner choice.** Approving an install review no longer accepts
   the declared effects: `approve(..., accept_effects=False)` by default (CLI
   `--accept-effects`), recorded on the review; without it every tool stays `send`
   (ARCH §4.4a). An update proposal keeps the choice made at first install.
10. **Built images are used.** A successful build is recorded in the runner's artifact
    index under its pin and under `build:<connector>:<context sha>`; `runner.install_spec`
    gives the fetch-only spec for `build: dockerfile`, and `RunnerOrchestrator.install`
    returns the built pin (or tells the owner to run `selfmcp connector build`, then
    `retry-install`). `mapping.run_spec` runs `build: dockerfile` as runtime `oci` with the
    image id. The build checks that the source still hashes to the approved context before
    it spends the approval, and the approval target binds a non-default Dockerfile path,
    target and build args (`<id>:<ctx>:<dockerfile sha>:<options sha>`).
11. **Production install/run path for packages.** The install reports a `launcher` (the
    package's single bin / console script, else the one named like the package: the
    npx/uvx rule); `run_spec` uses it when `entrypoint.command` is empty and applies
    `entrypoint.env`. The runner sends the curated entry's resolved lockfiles
    (`InstallSpec.files`) for catalog-origin connectors and the owner-approved OCI hosts
    for `oci` installs and runs. The #9 test calls production `install_spec`/`run_spec`
    unchanged except the registry URL (local test registry) and egress `none`, and checks
    read-only rootfs and the 160 MB limit with `docker inspect`.
12. **Smaller fixes.** The test quota count and run start share one transaction under
    `pg_advisory_xact_lock` (app and worker). `ai` `requirements.txt` must hash-pin every
    line and carry no option lines (checked on write and on install; the bridge always
    uses `--require-hashes` for `ai`); the sandbox's pytest tools are hash-pinned
    (`deploy/images/scaffold-python-test.txt`). Vendored dependencies must be permissive
    or MPL-2.0 (listed); empty/unknown licences are refused. The push route answers 400 on
    a non-numeric `Content-Length`.
13. **BuildKit confinement (recorded trade-off).** The build container runs with seccomp
    and AppArmor `unconfined`, CAP_SETUID/SETGID and `--oci-worker-no-process-sandbox`
    because rootless BuildKit needs its own user namespace, and the operator's hardened
    runtime (`runsc`) is not applied because BuildKit does not run under it. It is the
    least confined container in the system; accepted because every build needs a fresh
    approval of the exact Dockerfile and context, never runs for `ai` sources, has no
    secrets, a read-only context, 1 GB / 900 s and egress only to its registry hosts. A
    dedicated seccomp profile (moby's rootless one) is a follow-up.
14. The scaffold module is in `DEFAULT_MODULES` (after `selfmcp_server.connectors`).

## Results (dev Mac, 2026-12-04, after the review fixes)
| Command | Result |
|---|---|
| `uv run pytest packages -q` (+ `SELFMCP_TEST_DATABASE_URL`) | 2860 passed, 4 skipped, 1 failed (an M2a test asserting the old "Dockerfile builds arrive in M4" error; updated, 212/212 on rerun of the touched suites) |
| `uv run pytest tests/integration/scaffold -q` | 32 passed, 10 skipped (curated locks unresolved), 3 failed: `test_dockerfile_build` (2) and `test_vendored_pipeline`, all ENOSPC (Docker VM `/` at 100%) |
| `uv run ruff check .`, `mypy` (connectors, orchestrator, bridge) | clean |

## Not done
- Real package runs: blocked on the owner (`curated resolve` + `vendor_real.py fetch`,
  public downloads). `make ci-local` and the BuildKit build need free space in the Docker
  VM (it was at 100% during this work). The Node sandbox image now installs its
  dependencies from the lock at image build time (was: a git-ignored local folder);
  rebuilding it was not possible for the same reason.
- Panel screens for install reviews (with the accept-effects choice) and builds.
- The runner images carry the bridge, so they must be rebuilt for the install `launcher`.
- Number: 0054-0056 were left for parallel M4 workstreams; the integrator confirms.
- Live Telegram/mail (B5).

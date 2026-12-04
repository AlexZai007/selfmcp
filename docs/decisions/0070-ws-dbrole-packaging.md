# 0070 — WS-DBRole+Packaging: the app's own database role, wheel package data, reproducible builds, publish workflow

Date: 2026-12-04. Status: accepted; integrated by [ADR 0068](0068-m5-finish-integration.md). Closes from the
"Not done" of [ADR 0067](0067-m5-integration.md): the app as Postgres superuser (ADR 0049,
0064), the wheel without catalog / first-party manifests / vaultd compose files, the PyPI
workflow and the README "For AI agents" blocks. Touches ARCH §1.1, §6.4, §13.1, §13.4.
Reads ADR 0004, 0020, 0049, 0064.

## Context
vaultd must be the only reader of the `vault_*` tables (ARCH §6.4). Since M3 the app and
the worker connected as `selfmcp`, the Postgres superuser of the image, so grants could not
shut them out and vaultd logged `exclusive: False` (strict xfail in
`make e2e-install-provision`). The installer wheel shipped only `deploy/`, so from an
installed package cloud provisioning stopped at "lacks the vaultd compose files" and the
migration inferred against an empty catalog. Nothing published the wheels, and the README
had no install instructions for agents.

## Decisions
1. **Two roles in the stack.** `selfmcp` (the image's `POSTGRES_USER`, a superuser) stays
   the owner: it runs the migrations and hands out roles, nothing else.
   `selfmcp_app` (`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`)
   is what app, worker and `local-bootstrap` connect as. Kept name: existing data volumes
   keep working; the new role is added on the next start.
2. **Grants** (`selfmcp_core.db.roles.ensure_app_role`): SELECT, INSERT, UPDATE, DELETE on
   every table, view and partition of the schema except the `vault_*` prefix (no access at
   all) and `alembic_version` (read-only); sequences USAGE/SELECT/UPDATE; CREATE on the
   schema revoked; TRUNCATE, REFERENCES, TRIGGER revoked. Grants are added before
   anything is revoked, so a re-run beside a running stack never takes away a privilege
   the app uses. The only run-time DDL, the monthly `tool_call` partition, goes through
   `selfmcp_ensure_tool_call_partition`, now `SECURITY DEFINER` with
   `search_path = <schema>, pg_temp`. A later migration's tables get their grants on the
   next start; vault tables never do.
3. **One-shot `migrate` service** in `deploy/compose.yaml` (`db-migrate.sh` →
   `python -m selfmcp_core.db.roles migrate`): Alembic to head as the owner, then the
   grants. It is the only service holding `POSTGRES_PASSWORD` (read-only root, no data
   volume, network `core`, `restart: "no"`); app `depends_on` it with
   `service_completed_successfully`; `app-start.sh` only serves. New compose secret
   `SELFMCP_APP_DB_PASSWORD`, generated once and kept like `POSTGRES_PASSWORD` by the
   provisioner (`render.PRESERVED_KEYS`) and `write_local_env` (an older `local.env` gets
   one added). The one-shot starting again on a re-run is not a "change"
   (`render.compose_up_changed`), so an idempotent re-run still reports nothing changed.
4. **vaultd's exclusivity check names the administrator.** `access_report(...,
   admin_roles=)` / `SELFMCP_VAULTD_ADMIN_ROLES` (overlay: `selfmcp`): a superuser is never
   shut out by grants, so the owner is listed under `admin` and does not break
   `exclusive`; any other role that can read a vault table does. What makes this honest
   is decision 3 (only `migrate` and the installer's own `vault_db_role` step use the
   owner), checked by the e2e: app and worker hold only the `selfmcp_app` URL, their live
   sessions are `selfmcp_app`, which is no superuser and has no vault-table privilege.
   `test_vault_tables_readable_by_vaultd_only` is no longer an expected failure.
5. **Wheel package data** (`packages/installer/pyproject.toml` force-include): `_deploy/`
   adds `db-migrate.sh`, `compose.vaultd.yaml`, `compose.peers.yaml`; `_catalog/curated`
   (= `catalog/connectors`) and `_catalog/first_party/<id>/selfmcp.connector.yaml` for
   every first-party connector. `provision.phase_set.repo_bundle` prefers the packaged
   bundle (as Local mode already did); `ProvisionConfig.vault_overlay_dir` finds the
   overlays inside it; `upload.runtime.default_catalog` reads the packaged catalog first.
   So vaultd is on in the default provisioned stack from an installed wheel too.
   Unit tests keep the list whole (every first-party manifest, every bundle file the
   provisioner reads); `make dist-check` builds the core, device-helper and installer
   wheels twice (identical bytes, `SOURCE_DATE_EPOCH` = last commit), installs them into a
   throwaway venv and probes the package data from there.
6. **Reproducible images** (app, vaultd): base images by digest, Debian packages from a
   dated `snapshot.debian.org`, `SOURCE_DATE_EPOCH` for hatchling wheels, bytecode
   (hash-checked pyc) and `useradd`; apt/dpkg logs and caches removed; uv's
   `uv_cache.json` (source file times) and its RECORD line dropped. `make image-repro`
   builds each image twice without the layer cache and compares every file's path, type,
   mode, owner, size, link and SHA-256. File times are not compared: this machine's
   BuildKit 0.11 cannot rewrite layer timestamps (0.13 `rewrite-timestamp`), so the image
   digests still differ; equal digests are the release pipeline's job (M6).
7. **`.github/workflows/publish.yml`**: on a `v*` tag, versions must equal the tag;
   installer tests; `tools/dist_check.py`; then `pypa/gh-action-pypi-publish` with
   Trusted Publishing (OIDC, `id-token: write` in that job only) and attestations, behind
   the `pypi` environment. Written, never run (B8: PyPI names, trusted publisher).
8. **README "For AI agents"** (repository root, ≤ 30 lines, `test_readme.py`): macOS,
   Windows PowerShell, Windows Git Bash blocks; uv installed if missing and called by
   absolute path; identical `start` / `status --wait 480` lines; password only by
   `--password-stdin`; relay `NEEDS_USER` word for word; Codex approval of exactly
   these commands; `start --local` for no server. The distribution is
   `selfmcp-installer`, so the line is `uvx --from selfmcp-installer==<X.Y.Z>
   selfmcp-install …` (ARCH §13.1 wrote `uvx selfmcp-install==…`, which needs a PyPI
   distribution of that name: B8 decides).

## Why
A role is the only boundary Postgres enforces between the app and the vault tables, and
a superuser has none; moving migrations out of the app container also keeps the owner's
password out of the process that talks to the model. Package data makes the installed
installer the same as a checkout, which the one-line install needs. Content-reproducible
images and byte-reproducible wheels let anyone check that a release came from this tree.

## Not done
- Local mode (`start --local`) still runs without vaultd: it needs a published vaultd
  image ref and the `vault_db_role` step on the local stack (the app role holds there).
- Published images (`RELEASE_APP_IMAGE`, vaultd), GHCR digests, signed releases (M6, B8).
- Image digests are not yet identical across builds (decision 6).
- The owner role stays a superuser (the image's bootstrap user); a separate non-superuser
  owner would need `CREATE EXTENSION` moved to a bootstrap step.

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `uv run pytest packages/installer packages/device-helper` + `test_dbrole.py` + `test_app_role.py` (test DB) | 783 passed, 4 skipped |
| `make e2e-install-provision` (own tags `selfmcp-app:wsdbrole`, `selfmcp-vaultd:wsdbrole`) | 11 passed, 1 skipped (the Local test), **no xfail**; vaultd logs `exclusive: True, admin: ['selfmcp']`; re-run reports no change |
| `make e2e-install-local` (project `selfmcp-e2elocal-wsdbrole`, twice, `local.env` kept in `build/e2e-install-local/`) | 1 passed each run |
| `make vault-stack-e2e` | 7 passed |
| `make fakevps-e2e` on a second bed (`selfmcp-fakevps-wsdbrole`, own ports/state, `FAKEVPS_REUSE=1`) | 15 passed, 348 s |
| `make image-repro` (app, vaultd) | 0 content differences (17146 / 10084 paths) |
| `make dist-check` | wheels byte-identical over two builds; installed wheel finds bundle, vaultd overlays, 10 curated + mail, telegram |
| `make ci-local` | all run steps passed (unit-native 3819; unit-Linux 3798 on a re-run after one fixture timeout in `notes/test_pg_index.py`, unrelated; integration 120 passed / 1 skipped); Windows not run (B1/B7) |

Found on the way: `make e2e-install-local` could not run twice on the same project (each
run made new passwords for a kept Postgres volume); the test now keeps its `local.env`
per project (`E2E_LOCAL_PROJECT`). The old `selfmcp-e2elocal` volume has a password
nobody holds: use another project name or remove that volume by hand.

#!/usr/bin/env bash
# `make ci-local` (PLAN F5, ADR 0024): what CI would run, on the dev machine.
#
# Steps (at least what `make ci` checks): lint, typecheck, licences, static checks,
# test stack up (compose.test incl. the `registries` profile), unit tests of `packages`
# and `connectors` natively with the Postgres-backed tests required, `db upgrade` +
# `db check`, the same unit tests in a python:3.12 Linux container (against the same
# test DB), integration `-m "m1 or m2a or m2b or m3 or m4 or m5 or m6 or m7"`, and the Telegram connector in its own
# locked environment (mypy strict + its tests with Telethon). Every step runs even if an earlier one fails;
# logs and a summary go to build/ci-local/. Windows is never run here (owner-blocked: B1
# GitHub CI, B7 Windows machine) and the summary says so. Only the compose services this
# script started are stopped at the end.
#
# Env: CI_LOCAL_SKIP="unit-linux integration" skips steps (reported as "skipped").
#      CI_LOCAL_LINUX_IMAGE (default python:3.12-bookworm), CI_LOCAL_LINUX_NAME (container
#      name, default selfmcp-ci-local-linux), CI_LOCAL_KEEP_DB=1 keeps the
#      services this script started.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
OUT="${CI_LOCAL_OUT:-build/ci-local}"
UV="${UV:-uv}"
TEST_DB_URL="${TEST_DB_URL:-postgresql://selfmcp:selfmcp@127.0.0.1:55432/selfmcp}"
LINUX_IMAGE="${CI_LOCAL_LINUX_IMAGE:-python:3.12-bookworm}"
COMPOSE_TEST=(docker compose -f deploy/compose.test.yaml --profile registries)
UNIT_PATHS=(packages connectors)  # PLAN M2a acceptance: both trees
DB_ENV=(SELFMCP_REQUIRE_DB=1 "SELFMCP_TEST_DATABASE_URL=$TEST_DB_URL")
STARTED_SERVICES=""
SKIP=" ${CI_LOCAL_SKIP:-} "

mkdir -p "$OUT"
rm -f "$OUT"/*.log "$OUT"/summary.txt
SUMMARY="$OUT/summary.txt"
FAILED=0

{
  echo "SelfMCP ci-local $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "revision: $(git rev-parse --short HEAD 2>/dev/null || echo unknown)$(git diff --quiet 2>/dev/null || echo ' (+ local changes)')"
  echo "host: $(uname -sm); $($UV --version 2>/dev/null)"
  echo
} >"$SUMMARY"

step() {  # step <name> <command...>
  local name="$1"; shift
  local log="$OUT/$name.log"
  if [[ "$SKIP" == *" $name "* ]]; then
    printf '%-14s skipped (CI_LOCAL_SKIP)\n' "$name" | tee -a "$SUMMARY"
    return
  fi
  local t0=$SECONDS
  echo "==> $name"
  if "$@" >"$log" 2>&1; then
    printf '%-14s ok      %4ss  %s\n' "$name" $((SECONDS - t0)) "$log" | tee -a "$SUMMARY"
  else
    FAILED=1
    printf '%-14s FAILED  %4ss  %s\n' "$name" $((SECONDS - t0)) "$log" | tee -a "$SUMMARY"
    tail -n 15 "$log" | sed 's/^/    /'
  fi
}

running_services() {
  "${COMPOSE_TEST[@]}" ps --services --status running 2>/dev/null | sort
}

stack_up() {
  # Test DB + registries profile (PLAN M2a acceptance command). Remember what was not
  # running before, so only that is stopped afterwards.
  local before after rc=0
  before="$(running_services)"
  "${COMPOSE_TEST[@]}" up -d --wait || rc=1
  after="$(running_services)"  # also after a partial start, so stack_down cleans up
  STARTED_SERVICES="$(comm -13 <(echo "$before") <(echo "$after") | tr '\n' ' ')"
  echo "already running: ${before//$'\n'/ }"
  echo "started here:    ${STARTED_SERVICES:-none}"
  return $rc
}

stack_down() {
  [[ -z "${STARTED_SERVICES// /}" || "${CI_LOCAL_KEEP_DB:-0}" == 1 ]] && return 0
  # shellcheck disable=SC2086  # word-split service names on purpose
  "${COMPOSE_TEST[@]}" stop $STARTED_SERVICES >/dev/null 2>&1 || true
  # shellcheck disable=SC2086
  "${COMPOSE_TEST[@]}" rm -f $STARTED_SERVICES >/dev/null 2>&1 || true
  echo "stopped: $STARTED_SERVICES"
}

db_check() {
  SELFMCP_DATABASE_URL="$TEST_DB_URL" $UV run selfmcp db upgrade &&
    SELFMCP_DATABASE_URL="$TEST_DB_URL" $UV run selfmcp db check
}

unit_native() {
  env "${DB_ENV[@]}" $UV run pytest "${UNIT_PATHS[@]}" -q -p no:cacheprovider
}

unit_linux() {
  # Read-only source mount, venv and caches inside the container (and build/ for reuse).
  # The Postgres-backed tests run here too, against the host's test DB.
  # When the test DB is the compose.test `db` container, join its network and talk to it
  # directly: connections through host.docker.internal now and then stall in the SSL
  # handshake on Docker Desktop (ADR 0093), failing a random DB test with a timeout.
  local uv_version linux_db db_id db_net="" net_args=()
  uv_version="$($UV --version | awk '{print $2}')"
  linux_db="${TEST_DB_URL/127.0.0.1/host.docker.internal}"
  linux_db="${linux_db/localhost/host.docker.internal}"
  db_id="$("${COMPOSE_TEST[@]}" ps -q db 2>/dev/null | head -n 1)"
  if [[ -n "$db_id" && "$TEST_DB_URL" == *"127.0.0.1:55432/"* ]]; then
    db_net="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' \
      "$db_id" 2>/dev/null | awk '{print $1}')"
  fi
  if [[ -n "$db_net" ]]; then
    linux_db="${TEST_DB_URL/127.0.0.1:55432/db:5432}"
    net_args=(--network "$db_net")
  fi
  echo "linux test DB: ${db_net:-host.docker.internal}"
  mkdir -p "$OUT/linux-cache"
  docker run --rm --name "${CI_LOCAL_LINUX_NAME:-selfmcp-ci-local-linux}" ${net_args[@]+"${net_args[@]}"} \
    --add-host=host.docker.internal:host-gateway \
    -v "$ROOT":/src:ro -v "$ROOT/$OUT/linux-cache":/cache -w /src \
    -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_CACHE_DIR=/cache/uv -e UV_LINK_MODE=copy \
    -e PIP_CACHE_DIR=/cache/pip -e PYTHONDONTWRITEBYTECODE=1 \
    -e MYPY_CACHE_DIR=/tmp/mypy \
    -e SELFMCP_REQUIRE_DB=1 -e SELFMCP_TEST_DATABASE_URL="$linux_db" \
    "$LINUX_IMAGE" bash -euo pipefail -c "
      python --version; uname -sm
      pip install -q --disable-pip-version-check 'uv==$uv_version'
      uv sync --frozen --all-packages -q
      uv run --frozen pytest ${UNIT_PATHS[*]} -q -p no:cacheprovider"
}

integration() {
  # m3: the vaultd container bed needs the selfmcp-vaultd:dev image (`make vaultd-image`,
  # built here when missing); the WebAuthn tests skip without Chromium
  # (`make playwright-install`) unless SELFMCP_REQUIRE_BROWSER=1.
  docker image inspect selfmcp-vaultd:dev >/dev/null 2>&1 ||
    make --no-print-directory vaultd-image || return 1
  env "${DB_ENV[@]}" $UV run pytest tests/integration -m "m1 or m2a or m2b or m3 or m4 or m5 or m6 or m7" -q -p no:cacheprovider
}

step lint        $UV run ruff check .
step typecheck   $UV run mypy packages
step licences    $UV run python tools/check_licenses.py
step static      $UV run pytest tests/static -q -p no:cacheprovider
step stack-up    stack_up
step db-check    db_check
step unit-native unit_native
step unit-linux  unit_linux
step integration integration
step tg-typecheck make --no-print-directory telegram-typecheck UV="$UV"
step tg-own      make --no-print-directory telegram-test-own UV="$UV"
stack_down

printf '%-14s not run (B1/B7: no GitHub CI run, no Windows machine)\n' "windows" \
  | tee -a "$SUMMARY"
echo "Windows: not run (B1/B7)" | tee -a "$SUMMARY"
if [[ $FAILED == 0 ]]; then
  echo "ci-local: all run steps passed" | tee -a "$SUMMARY"
else
  echo "ci-local: FAILED (see $OUT)" | tee -a "$SUMMARY"
fi
exit $FAILED

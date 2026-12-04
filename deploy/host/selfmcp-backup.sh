#!/bin/sh
# Nightly SelfMCP backup (ARCH §14.2, ADR 0078); run by selfmcp-backup.timer, placed by
# the provisioner when a backup image is configured.
#   backup [check]: wrap the server keys (if the vault is unlocked), then
#   `selfmcp backup plan --json | runner backup | selfmcp backup record`.
# Secrets never leave pipes: the plan goes app -> runner on stdin only.
# An optional compose.backup.local.yaml next to the stack (e.g. a private CA for the
# target) is added to the runner's compose files.
set -eu
DEPLOY_DIR=${SELFMCP_DEPLOY_DIR:-/opt/selfmcp}
cd "$DEPLOY_DIR"
CMD=${1:-backup}
case "$CMD" in backup|check) ;; *) echo "usage: $0 [backup|check]" >&2; exit 2 ;; esac
base=$(grep '^COMPOSE_FILE=' .env | cut -d= -f2- || true)
[ -n "$base" ] || base=compose.yaml
COMPOSE_FILE="$base:compose.backup.yaml"
[ -f compose.backup.local.yaml ] && COMPOSE_FILE="$COMPOSE_FILE:compose.backup.local.yaml"
export COMPOSE_FILE
app() { docker compose exec -T app selfmcp backup "$@"; }

# the keeper wraps on unlock; this catches a key made since (no-op when locked; then
# `record` reports the run as failed if a key is missing from the wrapped file)
app wrap-keys >/dev/null 2>&1 || true
mounts=""
for m in $(app plan --volumes); do mounts="$mounts -v $m"; done
umask 077
result=$(app plan --json | docker compose run --rm -T --no-deps $mounts backup "$CMD") \
  || true
printf '%s\n' "$result" | app record

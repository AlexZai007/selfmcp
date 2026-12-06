#!/bin/sh
# SelfMCP Cloud host setup (ADR 0104, docs/CLOUD.md). Runs as root on the host, from the
# uploaded bundle (/opt/selfmcp-cloud/bundle); `make cloud-install` uploads and runs it.
# Idempotent: secrets are generated once and kept; re-runs only converge.
#
# What it does:
#   1. /opt/selfmcp-cloud: compose.cloud.yaml, cloud.env (secrets once), .env (images),
#      release.env (the images tenant stacks run; first taken from the owner's stack)
#   2. runner firewall scripts that read per-tenant rule folders (/run/selfmcp-fw/t-<name>)
#   3. web + provisioner (+ the statistics collector) up; the old hand-run collector
#      project (if any) is stopped, its data volume is reused by name
#   4. the owner's existing stack (ADOPT_DIR) is recorded as tenant OWNER_TENANT, keeping
#      its URL as an alias; its own Caddy is stopped (container only, volumes kept) and its
#      certificates are copied to the front proxy, which then takes ports 80/443
#
# Settings (environment): CLOUD_DOMAINS (comma list, preferred first), CLOUD_PUBLIC_IP,
# OWNER_TENANT (default: owner), ADOPT_DIR (default /opt/selfmcp), CLOUD_TLS (acme|internal),
# CLOUD_ACME_EMAIL, CLOUD_ACME_CA, CLOUD_IMAGE, CLOUD_CADDY_IMAGE, COLLECTOR_IMAGE,
# CLOUD_RATE_LIMIT (1|0), CLOUD_PROBE_IP (default CLOUD_PUBLIC_IP), RELEASE_IMAGES (KEY=ref
# pairs written to release.env; `make cloud-install CLOUD_RELEASE=1` passes the signed
# release's digests, which the host and the provisioner pull from the registry).
set -eu
ROOT=/opt/selfmcp-cloud
BUNDLE="$ROOT/bundle"
ADOPT_DIR="${ADOPT_DIR:-/opt/selfmcp}"
OWNER_TENANT="${OWNER_TENANT:-owner}"
: "${CLOUD_DOMAINS:?set CLOUD_DOMAINS}"
CLOUD_IMAGE="${CLOUD_IMAGE:-selfmcp-cloud:dev}"
CLOUD_CADDY_IMAGE="${CLOUD_CADDY_IMAGE:-selfmcp-front-caddy:dev}"
COLLECTOR_IMAGE="${COLLECTOR_IMAGE:-selfmcp-collector:local}"

log() { printf '[cloud] %s\n' "$*"; }
gen() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }
# set_kv FILE KEY VALUE: replace or append one KEY=VALUE line
set_kv() {
  f="$1"; k="$2"; v="$3"
  touch "$f"
  if grep -q "^$k=" "$f"; then
    grep -v "^$k=" "$f" > "$f.tmp"; printf '%s=%s\n' "$k" "$v" >> "$f.tmp"; mv "$f.tmp" "$f"
  else
    printf '%s=%s\n' "$k" "$v" >> "$f"
  fi
}
get_kv() { [ -f "$1" ] && sed -n "s/^$2=//p" "$1" | tail -1 || true; }

install -d -m 0750 "$ROOT" "$ROOT/tenants" "$ROOT/trash"
install -d -m 0755 "$ROOT/front"
install -m 0644 "$BUNDLE/compose.cloud.yaml" "$ROOT/compose.cloud.yaml"

# ---- 1. settings
ENVF="$ROOT/cloud.env"
umask 077
[ -n "$(get_kv "$ENVF" SELFMCP_CLOUD_PROVISIONER_TOKEN)" ] \
  || set_kv "$ENVF" SELFMCP_CLOUD_PROVISIONER_TOKEN "$(gen)"
set_kv "$ENVF" SELFMCP_CLOUD_DOMAINS "$CLOUD_DOMAINS"
set_kv "$ENVF" SELFMCP_CLOUD_PUBLIC_IP "${CLOUD_PUBLIC_IP:-}"
set_kv "$ENVF" SELFMCP_CLOUD_TLS "${CLOUD_TLS:-acme}"
set_kv "$ENVF" SELFMCP_CLOUD_ACME_EMAIL "${CLOUD_ACME_EMAIL:-}"
set_kv "$ENVF" SELFMCP_CLOUD_ACME_CA "${CLOUD_ACME_CA:-}"
set_kv "$ENVF" SELFMCP_CLOUD_RATE_LIMIT "${CLOUD_RATE_LIMIT:-1}"
set_kv "$ENVF" SELFMCP_CLOUD_TELEMETRY_UPSTREAM "127.0.0.1:8091"
set_kv "$ENVF" SELFMCP_CLOUD_PROBE_IP "${CLOUD_PROBE_IP:-${CLOUD_PUBLIC_IP:-}}"
chmod 0600 "$ENVF"

CENV="$ROOT/.env"
[ -n "$(get_kv "$CENV" SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET)" ] \
  || set_kv "$CENV" SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET "$(gen)"
set_kv "$CENV" COMPOSE_PROFILES collector
set_kv "$CENV" SELFMCP_CLOUD_IMAGE "$CLOUD_IMAGE"
set_kv "$CENV" SELFMCP_CLOUD_CADDY_IMAGE "$CLOUD_CADDY_IMAGE"
set_kv "$CENV" SELFMCP_COLLECTOR_IMAGE "$COLLECTOR_IMAGE"
set_kv "$CENV" SELFMCP_CLOUD_ADOPT_DIR "$ADOPT_DIR"
chmod 0600 "$CENV"
umask 022

# release.env: the images every tenant runs (the console rolls a new one out)
REL="$ROOT/release.env"
if [ ! -s "$REL" ] && [ -f "$ADOPT_DIR/.env" ]; then
  log "release.env from the owner's stack"
  grep -E '^SELFMCP_(APP|VAULTD|POSTGRES|ORCHESTRATOR|RUNNER_PYTHON|RUNNER_NODE|EGRESS_PROXY)_IMAGE=' \
    "$ADOPT_DIR/.env" > "$REL"
fi
for kv in ${RELEASE_IMAGES:-}; do set_kv "$REL" "${kv%%=*}" "${kv#*=}"; done
[ -s "$REL" ] || { echo "no release.env and no owner stack to take it from" >&2; exit 2; }
chmod 0644 "$REL"

# ---- 2. runner firewall that reads per-tenant folders
if [ -f "$BUNDLE/docker-user.rules" ]; then
  install -m 0755 "$BUNDLE/docker-user.rules" /usr/local/sbin/selfmcp-runner-fw-rules
  install -m 0755 "$BUNDLE/selfmcp-runner-fw.sh" /usr/local/sbin/selfmcp-runner-fw
  if systemctl list-unit-files selfmcp-runner-fw.service >/dev/null 2>&1; then
    systemctl restart selfmcp-runner-fw.service || true
  fi
fi
install -d -m 0755 /run/selfmcp-fw

# ---- 3. control plane up
cd "$ROOT"
if [ -f /opt/selfmcp-collector/compose.yaml ] && \
   docker ps --format '{{.Names}}' | grep -q '^selfmcp-collector-collector-1$'; then
  log "stopping the hand-run collector (its volume is reused)"
  (cd /opt/selfmcp-collector && docker compose stop collector && docker compose rm -f collector)
fi
docker compose -f compose.cloud.yaml up -d web provisioner
# a release's collector is a registry reference (pulled here); a local build is uploaded
case "$COLLECTOR_IMAGE" in
  */*) docker image inspect "$COLLECTOR_IMAGE" >/dev/null 2>&1 \
         || docker pull -q "$COLLECTOR_IMAGE" >/dev/null || true ;;
esac
if docker image inspect "$COLLECTOR_IMAGE" >/dev/null 2>&1; then
  docker compose -f compose.cloud.yaml up -d collector
else
  log "no collector image ($COLLECTOR_IMAGE): statistics routes answer 502 until it exists"
fi
for _ in $(seq 1 60); do
  docker compose -f compose.cloud.yaml exec -T web python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8700/healthz', timeout=2)" \
    >/dev/null 2>&1 && break
  sleep 1
done

# ---- 4. the owner's stack becomes a tenant; the front takes 80/443
if [ -f "$ADOPT_DIR/.env" ]; then
  url="$(get_kv "$ADOPT_DIR/.env" SELFMCP_PUBLIC_URL)"
  host="${url#https://}"; host="${host%%/*}"
  port="$(get_kv "$ADOPT_DIR/.env" SELFMCP_LOCAL_PORT)"; port="${port:-8000}"
  project="$(get_kv "$ADOPT_DIR/.env" COMPOSE_PROJECT_NAME)"; project="${project:-selfmcp}"
  # counts for the console (/_cloud/usage); used from the stack's next restart or update
  if [ -f "$ADOPT_DIR/app.env" ] && \
     [ -z "$(get_kv "$ADOPT_DIR/app.env" SELFMCP_CLOUD_USAGE_TOKEN)" ]; then
    (umask 077; set_kv "$ADOPT_DIR/app.env" SELFMCP_CLOUD_USAGE_TOKEN "$(gen)")
  fi
  log "adopting $ADOPT_DIR as tenant $OWNER_TENANT ($host, port $port)"
  docker compose -f compose.cloud.yaml exec -T web selfmcp-cloud adopt "$OWNER_TENANT" \
    --dir "$ADOPT_DIR" --project "$project" --port "$port" --host "$host" --alias "$host"
  profiles="$(get_kv "$ADOPT_DIR/.env" COMPOSE_PROFILES)"
  case ",$profiles," in
    *,cloud,*)
      cp -p "$ADOPT_DIR/.env" "$ADOPT_DIR/.env.before-cloud"
      newp="$(printf '%s' "$profiles" | tr ',' '\n' | grep -v '^cloud$' | paste -sd, -)"
      set_kv "$ADOPT_DIR/.env" COMPOSE_PROFILES "$newp"
      chmod 0600 "$ADOPT_DIR/.env"
      ;;
  esac
  if docker ps -a --format '{{.Names}}' | grep -q "^${project}-caddy-1\$"; then
    log "stopping the owner stack's own Caddy (volumes kept)"
    docker stop "${project}-caddy-1" >/dev/null
    docker rm "${project}-caddy-1" >/dev/null
  fi
  if [ ! -f "$ROOT/.front-certs-copied" ] && docker volume inspect "${project}_caddy-data" \
       >/dev/null 2>&1; then
    log "copying the owner stack's certificates to the front"
    docker compose -f compose.cloud.yaml create front >/dev/null 2>&1
    docker run --rm --network none -v "${project}_caddy-data:/from:ro" \
      -v selfmcp-cloud_front-data:/to --entrypoint sh "$CLOUD_CADDY_IMAGE" \
      -c 'cp -a /from/. /to/' && touch "$ROOT/.front-certs-copied"
  fi
fi

docker compose -f compose.cloud.yaml exec -T web selfmcp-cloud front
docker compose -f compose.cloud.yaml up -d front
if docker compose -f compose.cloud.yaml exec -T web selfmcp-cloud admin-setup 2>/dev/null; then
  log "open the link above to set the console password and authenticator (two hours)"
else
  log "console already set up (a new link: selfmcp-cloud admin-setup --reset)"
fi
log "done"

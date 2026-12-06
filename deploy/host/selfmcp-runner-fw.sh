#!/bin/sh
# SelfMCP runner firewall watcher (ADR 0029 #5, ADR 0032). The orchestrator writes one rule
# file per allow runner / install into STATE_DIR and waits for its ack; this loop runs
# `selfmcp-runner-fw-rules apply` (deploy/docker-user.rules) whenever the rule files change
# or the chains vanished (docker or host restart), within about a second.
# A polling loop, not a systemd path unit: the acks written by `apply` live in the same
# directory and would re-trigger a path watch forever.
set -eu
DIR="${SELFMCP_FW_STATE_DIR:-/run/selfmcp-fw}"
APPLY="${SELFMCP_FW_APPLY:-/usr/local/sbin/selfmcp-runner-fw-rules}"
mkdir -p "$DIR"
chmod 0755 "$DIR"
last=""
while :; do
  cur="$(cat "$DIR"/*.rules "$DIR"/*/*.rules 2>/dev/null | sha256sum)"
  if [ "$cur" != "$last" ] \
      || ! iptables -w -C DOCKER-USER -j SELFMCP-ALLOW 2>/dev/null \
      || ! iptables -w -C INPUT -j SELFMCP-INPUT 2>/dev/null; then
    if "$APPLY" apply "$DIR"; then
      last="$cur"
    else
      echo "selfmcp-runner-fw: apply failed, retrying" >&2
    fi
  fi
  sleep 1
done

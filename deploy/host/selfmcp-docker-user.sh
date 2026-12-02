#!/bin/sh
# SelfMCP DOCKER-USER rules (ARCHITECTURE §4.3). Idempotent; re-applied on docker restart.
# Runner and deploy networks (M3+) are allocated from SELFMCP_RUNNER_POOL (IPv4) and
# SELFMCP_RUNNER_POOL6 (IPv6) and may reach the public internet only: link-local/metadata,
# RFC1918, CGNAT, ULA and the host's own public addresses (SELFMCP_HOST_IP,
# SELFMCP_HOST_IP6, optional) are dropped. Core services are untouched.
set -eu
POOL="${SELFMCP_RUNNER_POOL:-10.213.0.0/16}"
POOL6="${SELFMCP_RUNNER_POOL6:-fd5e:1f00:213::/48}"
CHAIN=SELFMCP-RUNNERS
iptables -w -N "$CHAIN" 2>/dev/null || iptables -w -F "$CHAIN"
iptables -w -A "$CHAIN" -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
for dst in 169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 ${SELFMCP_HOST_IP:-}; do
  iptables -w -A "$CHAIN" -s "$POOL" -d "$dst" -j DROP
done
iptables -w -C DOCKER-USER -j "$CHAIN" 2>/dev/null || iptables -w -I DOCKER-USER 1 -j "$CHAIN"

# IPv6: Docker creates DOCKER-USER in ip6tables when its IPv6 firewalling is on (the
# default since Docker 27). Without that chain no container gets routed IPv6 through
# Docker's rules; the M3 orchestrator also creates runner networks without IPv6 unless
# this chain exists (ADR 0011).
if command -v ip6tables >/dev/null 2>&1 && ip6tables -w -L DOCKER-USER -n >/dev/null 2>&1; then
  ip6tables -w -N "$CHAIN" 2>/dev/null || ip6tables -w -F "$CHAIN"
  ip6tables -w -A "$CHAIN" -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
  for dst in fe80::/10 fc00::/7 ${SELFMCP_HOST_IP6:-}; do
    ip6tables -w -A "$CHAIN" -s "$POOL6" -d "$dst" -j DROP
  done
  ip6tables -w -C DOCKER-USER -j "$CHAIN" 2>/dev/null || ip6tables -w -I DOCKER-USER 1 -j "$CHAIN"
fi

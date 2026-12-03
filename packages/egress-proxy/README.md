# egress-proxy

Purpose: the only way an egress `allow` runner reaches a host name. Runners have no DNS;
this proxy resolves names itself and allows exact names and one-label wildcards from the
runner's approved list (ARCH §4.8, ADR 0020 #7, ADR 0029). A name without a port allows
any port of it (mail: 993/465/587); `name:port` pins one.

Interface:
- `selfmcp-egress-proxy` (image `deploy/images/egress-proxy.Dockerfile`), listens on
  `SELFMCP_EGRESS_LISTEN` (`0.0.0.0:3128`); `CONNECT host:port` and absolute-form
  `http://` requests. The client is identified by its source subnet (one /28 per runner).
- Policy `SELFMCP_EGRESS_POLICY` (JSON, written by the orchestrator into a volume, reloaded
  on change): `{"rules": [{"source", "instance", "hosts"}], "allow_private": []}`.
  IP literals, numeric IPv4 forms and whole-TLD wildcards are refused; names resolving to an
  address on the shared deny list (`selfmcp_core.netdeny`: private, loopback, link-local,
  CGNAT, multicast, reserved, 6to4, Teredo; NAT64/IPv4-mapped by the embedded IPv4) are
  refused unless in `allow_private` (test registries). The image installs core `--no-deps`.
- Decisions are logged as `decision=allow|deny instance=... host=... port=...`.

How to test: `uv run pytest packages/egress-proxy`; through real runners in
`tests/integration/runners/test_runners.py::test_allow_egress_proxy_only_listed_names_no_dns`.

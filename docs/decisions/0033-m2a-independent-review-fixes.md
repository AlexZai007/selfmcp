# 0033 — Independent M2a review: login hash cost, remote SSRF guard, smaller fixes

Date: 2026-12-03. Status: accepted. Follows ADR 0031 (first review) and ADR 0032 (hub ↔
runner path); closes the Argon2 item listed as Open in ADR 0032.

## Context
An independent review of the integrated M2a tree reran `make ci-local` and
`make fakevps-e2e` and attacked the new code by hand. It found one blocker, one major and
seven minor issues:
- **Blocker:** the owner login hash (Argon2id, m = 256 MiB) cannot run inside the app
  container (350m, ~142 MiB in use). Bootstrap, sign-in, the setup page and consent all
  need it. The fake VPS was green only because `harness.py` set
  `SELFMCP_AUTH_ARGON2_MEMORY_KIB=65536`.
- **Major:** remote connectors had no request-forgery (SSRF) guard. `{config.x}` in the
  host part of `source.url` skipped the manifest's host check, and the app connected
  straight from the core network without checking resolved addresses.

## Decisions
1. **Login hash m = 64 MiB, t = 4, p = 1** (`AuthConfig` defaults). This is above the OWASP
   floor (46 MiB, t = 1). Two concurrent logins (`login_concurrency = 2`) peak at 128 MiB
   next to the app. The vault KEK keeps m = 256 MiB inside vaultd (M3, 320 MB limit). The
   fake-VPS override is removed, so both e2e suites now run with the real default. Hashes
   carry their own parameters, so a hash made with the old default still verifies, but at
   256 MiB. No deployment exists yet, so there is no rehash-on-login step.
2. **Remote connector SSRF guard** (`connectors/remote_net.py`):
   - `check_remote_url` runs on the URL after the templates are filled: https, no
     credentials or fragment, a public host name (`netdeny.host_problem`) or a public IP
     literal (`netdeny.address_denied`). If the check fails, no provider is built and the
     failure is logged.
   - `PinnedTransport` (httpx2) handles every request. It resolves the host once, refuses
     the request if *any* address is denied, and connects to the pinned IP. The Host header
     and TLS SNI keep the name, so the certificate is still checked against the name. It
     never uses proxies from the environment. `RemoteUpstream` takes it through a new
     `transport` factory. M1 remotes declared in settings are unchanged.
   - Why not the egress proxy: remote connectors are owner-reviewed, run in the app and
     already carry header secrets. Pinning in-process is the same pattern as `auth/cimd.py`
     and needs no new hop.
3. **Retries in `RunnerOrchestrator.rpc`**: idempotent methods (`initialize`, `ping`,
   `*/list`) are retried once after any failure. Other methods (`tools/call`) are retried
   only when the request cannot have reached the connector:
   - connect refused, or the socket is missing;
   - bridge 401 (the token belongs to an older child process);
   - bridge 503 ("connector is not running", raised before anything is written to it).

   A reply lost after the request was sent fails the call, so a send never runs twice.
4. **Hub keeps providers current.** A provider is rebuilt when the instance config or the
   manifest hash changes, because the remote URL and headers are filled when it is built.
   A removed instance's provider is dropped after its removal has been synced to the
   catalog once.
5. **Look-alikes** (`connectors/policy.py`):
   - New mappings: `3`→e, `℮ ℯ ⅇ ǝ ə ɘ`→e, `ʋ`→u (was v).
   - Canadian syllabics look-alikes are mapped, and the script counts in the mixed-script
     check.
   - Negative circled and negative squared Latin capitals (U+1F150, U+1F170) are folded,
     because NFKC leaves them alone.
   - `publisher.name` goes through `check_setup_text` (`policy.safe_publisher`) wherever
     it is shown: the setup frame and the review summary. A refused name is replaced by
     "publisher name refused".
6. **Connection strings** (`infer.py`): ADO.NET/ODBC strings (`Server=`/`Data Source=`/
   `Driver=` together with `Password=`/`Pwd=`/`User Id=`/`Database=`) are detected, and
   so is a URL or keyword string behind one `ENV_NAME=` (or `export ENV_NAME=`) prefix.
   `API_KEY=x npx pkg` is still a command.
7. **Host rules** (`netdeny.py`):
   - `.home`, `.svc` and `.cluster.local` are internal suffixes.
   - Wildcards over two-label public suffixes (`*.co.uk`, `*.com.au`; a short list of
     second-level labels under a two-letter TLD) count as whole-domain wildcards.
   - `.test` and `.example` (RFC 2606) stay allowed: fixtures use them and public DNS
     never resolves them. The resolved-address checks (egress proxy, `PinnedTransport`,
     CIMD) are the real guard.
8. **Local mode serves remote connectors only** in M2a. Runner connectors need the
   `connectors` profile and the host firewall (cloud mode or the fake VPS). The in-process
   path is covered by `tests/connectors/test_runner_hub.py`. A `--connectors` local
   profile without the host firewall would weaken isolation silently, so it is not added.
9. **Memory budget by M3** (ARCH §1.2): about 2.2 GB of limits with connectors and the
   vault, before the host's share. Limits are caps, not reservations: the measured whole
   fake VPS was 1.41 GiB. A 2 GB host relies on the installer's 2 GB swapfile (vaultd
   never swaps), and 3 GB is recommended for connectors + vault. `test_bundle.py`
   records the sum.

## Tests
- `packages/server/tests/connectors/test_runner_hub.py`:
  - a templated host filled with metadata, private or internal names builds no provider;
  - a public name that resolves to a private address, or to a mix of public and metadata
    addresses, is refused, and an accepted request goes to the pinned IP with Host and
    SNI kept;
  - the provider is rebuilt on a config change and dropped after removal;
  - `tools/call` is not retried after a lost reply, but is retried when the request was
    never sent.
- `packages/server/tests/connectors/test_m2a_final_review.py`: the look-alikes listed by
  the reviewer, publisher names, the new connection-string forms, host rules, and the
  login hash staying inside the app limit.
- `make fakevps-e2e` without the Argon2 override.

"""Hostname/TLS chain (ARCH §13.4, ADR 0064): candidates, staging before production,
fallback on rate limits and DNS refusals, the record on the server. Scripted remote."""

from __future__ import annotations

import json
from datetime import timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import pytest
from provision_fakes import BUNDLE, FakeRemote, res

from selfmcp_installer.provision import ProvisionConfig, ProvisionError, render
from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision import tls as tl

pytestmark = pytest.mark.m5

IP = "192.0.2.10"  # TEST-NET-1
SSLIP = "192-0-2-10.sslip.io"
STAGING = "https://pebble-staging:14000/dir"
PROD = "https://pebble:14000/dir"


def chain_cfg(tmp_path: Path, **kw: Any) -> ProvisionConfig:
    pem = tmp_path / "root.pem"
    pem.write_bytes(b"-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n")
    data: dict[str, Any] = {
        "host": "127.0.0.1", "port": 2232, "env": "fakevps", "public_ip": IP,
        "key_path": tmp_path / "id", "known_hosts_path": tmp_path / "kh",
        "bundle_dir": BUNDLE, "acme_staging_ca": STAGING, "acme_staging_root": pem,
        "acme_ca": PROD, "acme_root": pem, "tls_verify_root": pem, "tls_timeout": 5,
        "dns_overrides": {SSLIP: IP}, "vault": False,
    }
    data.update(kw)
    return ProvisionConfig.model_validate(data)


# ---------------------------------------------------------------- names
def test_sslip_names() -> None:
    assert tl.sslip_name(ip_address("203.0.113.10")) == "203-0-113-10.sslip.io"
    assert tl.sslip_name(ip_address("2001:db8::1")) == "2001-db8--1.sslip.io"
    assert tl.sslip_name(ip_address("::1")) is None  # label would start with '-'


def test_candidate_urls() -> None:
    assert tl.Candidate("ip", "2001:db8::1").url == "https://[2001:db8::1]"
    assert tl.Candidate("ip", IP).caddy_address == f"https://{IP}"
    assert tl.Candidate("sslip", SSLIP).caddy_address == SSLIP


async def test_candidates_domain_then_sslip_then_ip(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path, site_address="hub.example.org",
                    dns_overrides={"hub.example.org": IP, SSLIP: IP})
    cands, notes = await tl.candidates(cfg, tl.resolver_for(cfg))
    assert [c.kind for c in cands] == ["domain", "sslip", "ip"] and notes == []


async def test_domain_pointing_elsewhere_falls_back_with_a_note(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path, site_address="hub.example.org",
                    dns_overrides={"hub.example.org": "198.51.100.1"})
    cands, notes = await tl.candidates(cfg, tl.resolver_for(cfg))
    assert [c.kind for c in cands] == ["ip"]  # sslip missing from overrides too
    assert "points to 198.51.100.1, not 192.0.2.10" in notes[0]
    assert "does not resolve" in notes[1]


async def test_second_opinion_adds_the_servers_answer(tmp_path: Path) -> None:
    """ADR 0086: a laptop behind a fake-ip VPN resolves sslip.io to 198.18.x; the server's
    resolver gives the real address, so sslip stays in the chain (with a note)."""
    async def laptop(name: str) -> set[str]:
        return {"198.18.0.7"}

    async def server(name: str) -> set[str]:
        return {IP} if name == SSLIP else set()

    notes: list[str] = []
    cfg = chain_cfg(tmp_path, dns_overrides={})
    cands, cnotes = await tl.candidates(cfg, tl.second_opinion(laptop, server, notes))
    assert [c.kind for c in cands] == ["sslip", "ip"] and cnotes == []
    assert len(notes) == 1 and "198.18.0.7" in notes[0] and IP in notes[0]

    agree: list[str] = []
    await tl.second_opinion(server, server, agree)(SSLIP)
    assert agree == []  # same answer: no note


async def test_server_resolver_parses_getent(tmp_path: Path) -> None:
    r = FakeRemote().on(r"getent ahosts", f"{IP}\n{IP}\nnot-an-ip\n")
    assert await st.server_resolver(r)(SSLIP) == {IP}
    assert await st.server_resolver(r)("bad name;rm") == set()
    assert sum("getent" in c for c in r.commands) == 1  # invalid names never reach a shell


async def test_prod_hostname_prepare_asks_the_server(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path, env="prod", dns_overrides={}, tls_verify_root=None,
                    acme_ca=None, acme_root=None, acme_staging_root=None,
                    acme_staging_ca=tl.LE_PRODUCTION.replace("acme-v02", "acme-staging-v02"))
    r = FakeRemote().on(r"getent ahosts", f"{IP}\n").on(r"date \+%s", "1700000000\n")

    async def fake_ip(name: str) -> set[str]:
        return {"198.18.0.7"}

    ctx = st.StepContext(cfg, r, in_container=False)
    notes = await st.hostname_prepare(ctx, fake_ip)
    assert ctx.site is not None and ctx.site.kind == "sslip", notes
    assert any("VPN or DNS filter" in n for n in notes)


def test_prod_uses_system_dns_and_lets_encrypt(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path, env="prod", dns_overrides={}, tls_verify_root=None,
                    acme_ca=None, acme_root=None, acme_staging_ca=tl.LE_PRODUCTION.replace(
                        "acme-v02", "acme-staging-v02"), acme_staging_root=None)
    assert tl.resolver_for(cfg) is tl.system_resolver
    stages = tl.issuers(cfg, tl.Candidate("ip", IP))
    assert [i.stage for i in stages] == ["staging", "production"]
    assert stages[1].ca == "https://acme-v02.api.letsencrypt.org/directory"
    assert all(i.profile == "shortlived" for i in stages)  # LE IP certificates
    assert tl.issuers(cfg, tl.Candidate("sslip", SSLIP))[0].profile is None


def test_test_only_knobs_refused_in_prod(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="test-only"):
        chain_cfg(tmp_path, env="prod", tls_verify_root=None)  # dns_overrides still set
    with pytest.raises(ValueError, match="public_ip"):
        chain_cfg(tmp_path, host="vps.example.org", public_ip=None)


# ---------------------------------------------------------------- CA answers
@pytest.mark.parametrize(("error", "kind"), [
    ("HTTP 429 urn:ietf:params:acme:error:rateLimited - too many certificates", "rate_limited"),
    ("HTTP 400 urn:ietf:params:acme:error:dns - NXDOMAIN looking up A", "refused"),
    ("urn:ietf:params:acme:error:rejectedIdentifier: IP addresses not allowed", "refused"),
    ("HTTP 403 urn:ietf:params:acme:error:unauthorized - Invalid response", "other"),
    ("dial tcp: connection refused", "other"),
])
def test_classify(error: str, kind: str) -> None:
    assert tl.classify(error) == kind


def test_caddy_events_and_storage_keys() -> None:
    lines = "\n".join([
        json.dumps({"level": "error", "msg": "could not get certificate from issuer",
                    "identifier": SSLIP, "error": "HTTP 429 rateLimited"}),
        "not json",
        json.dumps({"msg": "certificate obtained successfully", "identifier": IP}),
    ])
    assert tl.caddy_events(lines, SSLIP) == (False, "HTTP 429 rateLimited")
    assert tl.caddy_events(lines, IP) == (True, None)
    assert tl.issuer_key("https://acme-v02.api.letsencrypt.org/directory") == \
        "acme-v02.api.letsencrypt.org-directory"
    assert tl.issuer_key(PROD) == "pebble-14000-dir"


def test_issuer_is_in_the_site_block(tmp_path: Path) -> None:
    """Caddy gives an IP its internal CA unless the site block names the issuer."""
    cfg = chain_cfg(tmp_path, acme_email="ops@example.org")
    tmpl = (BUNDLE / "Caddyfile.tmpl").read_text()
    issuer = tl.issuers(cfg, tl.Candidate("ip", IP))[0]
    out = render.render_caddyfile(tmpl, cfg, site_address=f"https://{IP}",
                                  acme_global=tl.chain_global(tl.Candidate("ip", IP),
                                                              cfg.acme_email),
                                  site_tls=tl.site_tls(issuer))
    assert (f"https://{IP} {{\n\ttls {{\n\t\tissuer acme {{\n\t\t\tdir {STAGING}\n"
            in out)
    assert "trusted_roots /etc/selfmcp-caddy/acme-staging-root.pem" in out
    assert "profile shortlived" in out and "email ops@example.org" in out
    assert "cert_issuer" not in out and f"default_sni {IP}" in out
    assert "default_sni" not in tl.chain_global(tl.Candidate("sslip", SSLIP), None)
    with pytest.raises(render.TemplateError, match="site block"):
        render.render_caddyfile("$acme_global\n", cfg, site_address="x.example.org",
                                acme_global="", site_tls="tls internal")


def test_record_round_trip_and_pause() -> None:
    rec = tl.HostnameRecord(kind="sslip", name=SSLIP, url=f"https://{SSLIP}",
                            issued={SSLIP: PROD},
                            rate_limited={"x.example.org": "2026-12-01T00:00:00+00:00"})
    again = tl.HostnameRecord.parse(rec.dump())
    assert again == rec
    when = tl.now_utc()
    rec.rate_limited["y.example.org"] = when.isoformat()
    assert rec.paused("y.example.org", when + timedelta(days=6))
    assert not rec.paused("y.example.org", when + timedelta(days=8))
    assert tl.HostnameRecord.parse(b"not json") == tl.HostnameRecord()


# ---------------------------------------------------------------- the walk
class Caddy:
    """Scripted Caddy: which (CA key, name) certificates exist and what the log says."""

    def __init__(self, remote: FakeRemote) -> None:
        self.remote = remote
        self.stored: set[tuple[str, str]] = set()
        self.errors: dict[tuple[str, str], str] = {}
        self.reloads: list[str] = []
        remote.on(r"date \+%s", "1700000000\n")
        remote.on(r"exec -T caddy find /data/caddy/certificates", self._find)
        remote.on(r"logs --no-log-prefix --since", self._logs)
        remote.on(r"restart caddy", self._reload)
        remote.on(r"curl -fsS -o /dev/null", 0)

    def _current_ca(self) -> str:
        text = self.remote.files["/opt/selfmcp/caddy/Caddyfile"].decode()
        for line in text.splitlines():
            if line.strip().startswith("dir "):  # the site block's issuer
                return line.split()[1]
        raise AssertionError("no issuer in the Caddyfile")

    def _name(self, cmd: str) -> str:
        return cmd.split("-name ")[1].strip("'").removesuffix(".crt")

    def _find(self, cmd: str) -> Any:
        name = self._name(cmd)
        ca = self._current_ca()
        if (ca, name) in self.errors:
            return res(cmd)
        self.stored.add((ca, name))  # Caddy got it
        return res(cmd, 0, f"/data/caddy/certificates/{tl.issuer_key(ca)}/{name}/{name}.crt\n")

    def _logs(self, cmd: str) -> Any:
        ca = self._current_ca()
        lines = [json.dumps({"msg": "could not get certificate from issuer",
                             "identifier": n, "error": e})
                 for (c, n), e in self.errors.items() if c == ca]
        return res(cmd, 0, "\n".join(lines))

    def _reload(self, cmd: str) -> Any:
        self.reloads.append(self._current_ca())
        return res(cmd)


async def prepared(cfg: ProvisionConfig, remote: FakeRemote) -> st.StepContext:
    ctx = st.StepContext(cfg, remote, in_container=True)
    await st.hostname_prepare(ctx, tl.resolver_for(cfg))
    await st.write_deploy_files(ctx)
    return ctx


async def test_staging_then_production_then_recorded(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path)
    remote = FakeRemote()
    caddy = Caddy(remote)
    ctx = await prepared(cfg, remote)
    assert ctx.site == tl.Candidate("sslip", SSLIP) and ctx.issuer
    assert ctx.issuer.stage == "staging"  # the first deploy never asks production
    result = await st.hostname_tls(ctx)
    assert result.status == "changed" and SSLIP in result.detail
    assert (STAGING, SSLIP) in caddy.stored and (PROD, SSLIP) in caddy.stored
    assert caddy.reloads == [PROD]  # staging was already rendered before compose up
    record = json.loads(remote.files["/opt/selfmcp/hostname.json"])
    assert record["kind"] == "sslip" and record["issued"] == {SSLIP: PROD}
    env = render.parse_env(remote.files["/opt/selfmcp/.env"].decode())
    assert env["SELFMCP_PUBLIC_URL"] == f"https://{SSLIP}"
    assert remote.ran(f"--connect-to ::127.0.0.1: https://{SSLIP}/healthz")
    assert remote.ran("--cacert /opt/selfmcp/caddy/verify-root.pem")

    # Re-run: production directly, verify only, nothing issued again.
    remote2 = FakeRemote()
    remote2.files = dict(remote.files)
    caddy2 = Caddy(remote2)
    ctx2 = await prepared(cfg, remote2)
    assert ctx2.issuer is not None and ctx2.issuer.stage == "production"
    assert (await st.hostname_tls(ctx2)).status == "ok"
    assert caddy2.stored == set() and caddy2.reloads == []


async def test_rate_limit_moves_to_the_ip_certificate(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path)
    remote = FakeRemote()
    caddy = Caddy(remote)
    caddy.errors[(PROD, SSLIP)] = "HTTP 429 urn:ietf:params:acme:error:rateLimited"
    ctx = await prepared(cfg, remote)
    result = await st.hostname_tls(ctx)
    assert f"https://{IP} [ip]" in result.detail and "rate_limited" in result.detail
    record = tl.HostnameRecord.parse(remote.files["/opt/selfmcp/hostname.json"])
    assert record.kind == "ip" and SSLIP in record.rate_limited
    caddyfile = remote.files["/opt/selfmcp/caddy/Caddyfile"].decode()
    assert f"https://{IP} {{" in caddyfile and "profile shortlived" in caddyfile
    env = render.parse_env(remote.files["/opt/selfmcp/.env"].decode())
    assert env["SELFMCP_PUBLIC_URL"] == f"https://{IP}"
    assert remote.ran("up -d 2>&1")  # app recreated with the new public URL

    # Within a week the rate-limited name is not tried again.
    remote2 = FakeRemote()
    remote2.files = dict(remote.files)
    Caddy(remote2)
    ctx2 = st.StepContext(cfg, remote2, in_container=True)
    notes = await st.hostname_prepare(ctx2, tl.resolver_for(cfg))
    assert ctx2.site == tl.Candidate("ip", IP) and "rate limit" in notes[0]


async def test_dns_refusal_at_staging_never_reaches_production(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path)
    remote = FakeRemote()
    caddy = Caddy(remote)
    caddy.errors[(STAGING, SSLIP)] = "urn:ietf:params:acme:error:dns - NXDOMAIN"
    ctx = await prepared(cfg, remote)
    result = await st.hostname_tls(ctx)
    assert "[ip]" in result.detail
    assert (PROD, SSLIP) not in caddy.stored


async def test_other_errors_stop_with_the_ca_reason(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path, tls_timeout=0.01)
    remote = FakeRemote()
    caddy = Caddy(remote)
    caddy.errors[(STAGING, SSLIP)] = "HTTP 403 urn:ietf:params:acme:error:unauthorized"
    ctx = await prepared(cfg, remote)
    with pytest.raises(ProvisionError, match=r"no staging certificate .*unauthorized"):
        await st.hostname_tls(ctx)


async def test_untrusted_production_certificate_fails(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path)
    remote = FakeRemote()
    Caddy(remote)
    remote.on(r"curl -fsS -o /dev/null", res("curl", 60, "", "SSL certificate problem"))
    ctx = await prepared(cfg, remote)
    ctx.cfg = cfg
    with pytest.raises(ProvisionError, match="trusted certificate"):
        await st._verify_served(ctx, tl.Candidate("sslip", SSLIP), budget=0)


async def test_fixed_mode_is_untouched(cfg_data: dict[str, Any]) -> None:
    cfg = ProvisionConfig.model_validate(cfg_data)
    ctx = st.StepContext(cfg, FakeRemote(), in_container=True)
    assert await st.hostname_prepare(ctx, tl.resolver_for(cfg)) == []
    assert ctx.site is None and ctx.public_url == "https://selfmcp.test"
    assert (await st.hostname_tls(ctx)).detail == "fixed site selfmcp.test"


# ---------------------------------------------------------------- re-runs keep a working install
def _copy(remote: FakeRemote) -> FakeRemote:
    again = FakeRemote()
    again.files = dict(remote.files)
    return again


async def _ip_after_refusal(cfg: ProvisionConfig) -> FakeRemote:
    remote = FakeRemote()
    caddy = Caddy(remote)
    caddy.errors[(STAGING, SSLIP)] = "urn:ietf:params:acme:error:dns - NXDOMAIN"
    await st.hostname_tls(await prepared(cfg, remote))
    assert tl.HostnameRecord.parse(remote.files["/opt/selfmcp/hostname.json"]).kind == "ip"
    return remote


async def test_rerun_after_a_refused_fallback_keeps_the_ip(tmp_path: Path) -> None:
    """sslip resolves again on the re-run, but the working IP install is kept as is."""
    cfg = chain_cfg(tmp_path)
    good = await _ip_after_refusal(cfg)
    remote2 = _copy(good)
    caddy2 = Caddy(remote2)
    ctx2 = st.StepContext(cfg, remote2, in_container=True)
    notes = await st.hostname_prepare(ctx2, tl.resolver_for(cfg))
    assert ctx2.site == tl.Candidate("ip", IP) and ctx2.issuer is not None
    assert ctx2.issuer.stage == "production" and "from the panel" in notes[-1]
    written, _ = await st.write_deploy_files(ctx2)
    assert written == []  # Caddyfile and .env unchanged
    result = await st.hostname_tls(ctx2)
    assert result.status == "ok" and caddy2.reloads == [] and caddy2.stored == set()
    assert remote2.files == good.files


async def test_rerun_after_the_rate_limit_pause_keeps_the_ip(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path)
    remote = FakeRemote()
    caddy = Caddy(remote)
    caddy.errors[(PROD, SSLIP)] = "HTTP 429 urn:ietf:params:acme:error:rateLimited"
    await st.hostname_tls(await prepared(cfg, remote))
    record = tl.HostnameRecord.parse(remote.files["/opt/selfmcp/hostname.json"])
    record.rate_limited[SSLIP] = (tl.now_utc() - timedelta(days=8)).isoformat()
    remote2 = _copy(remote)
    remote2.files["/opt/selfmcp/hostname.json"] = record.dump()
    caddy2 = Caddy(remote2)
    ctx2 = await prepared(cfg, remote2)
    assert ctx2.site == tl.Candidate("ip", IP)
    assert (await st.hostname_tls(ctx2)).status == "ok" and caddy2.reloads == []
    env = render.parse_env(remote2.files["/opt/selfmcp/.env"].decode())
    assert env["SELFMCP_PUBLIC_URL"] == f"https://{IP}"


async def test_failed_move_restores_the_working_site(tmp_path: Path) -> None:
    """The recorded name is gone (e.g. the domain's DNS moved): the chain moves on, and
    when that move fails the previous Caddyfile and .env come back."""
    cfg = chain_cfg(tmp_path, site_address="hub.example.org",
                    dns_overrides={"hub.example.org": IP, SSLIP: IP})
    remote = FakeRemote()
    Caddy(remote)
    await st.hostname_tls(await prepared(cfg, remote))
    assert tl.HostnameRecord.parse(remote.files["/opt/selfmcp/hostname.json"]).kind == \
        "domain"
    good = dict(remote.files)
    moved = chain_cfg(tmp_path, site_address="hub.example.org", tls_timeout=0.01,
                      dns_overrides={"hub.example.org": "198.51.100.1", SSLIP: IP})
    remote2 = _copy(remote)
    caddy2 = Caddy(remote2)
    caddy2.errors[(STAGING, SSLIP)] = "HTTP 403 urn:ietf:params:acme:error:unauthorized"
    ctx2 = await prepared(moved, remote2)
    assert ctx2.site == tl.Candidate("sslip", SSLIP)
    with pytest.raises(ProvisionError, match="unauthorized"):
        await st.hostname_tls(ctx2)
    for rel in ("caddy/Caddyfile", ".env"):
        assert remote2.files[f"/opt/selfmcp/{rel}"] == good[f"/opt/selfmcp/{rel}"]
    assert caddy2.reloads[-1] == PROD  # Caddy restarted on the restored file


async def test_owner_hostname_change_walks_from_the_first_candidate(tmp_path: Path) -> None:
    cfg = chain_cfg(tmp_path)
    good = await _ip_after_refusal(cfg)
    remote2 = _copy(good)
    Caddy(remote2)
    ctx2 = await prepared(cfg.model_copy(update={"hostname_change": True}), remote2)
    assert ctx2.site == tl.Candidate("sslip", SSLIP)
    result = await st.hostname_tls(ctx2)
    assert result.status == "changed" and f"https://{SSLIP} [sslip]" in result.detail

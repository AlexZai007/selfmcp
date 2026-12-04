"""Call log against real Postgres (skipped without SELFMCP_TEST_DATABASE_URL)."""

import asyncio
import gc
import statistics
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from typer.testing import CliRunner

from selfmcp_core.contracts import CallRecord, ToolResult
from selfmcp_core.testing.fakes import StaticToolProvider, call_context, principal, tool_def
from selfmcp_server.calllog.stats import collect
from selfmcp_server.calllog.writer import PgCallLog, ensure_partitions

pytestmark = pytest.mark.integration


def rec(tool, *, ts, status="ok", eval_run_id=None, family="codex", ms=5):
    return CallRecord(ts=ts, call_id=f"c_{uuid.uuid4().hex[:8]}",
                      client_connection_id=uuid.uuid4(), client_family=family,
                      client_mode="compact", protocol_version="2026-07-28", tool=tool,
                      upstream="u_ns", tier="catalog", via="call_tool", args_hash=b"\1" * 32,
                      args_size=10, duration_ms=ms, status=status, eval_run_id=eval_run_id)


async def test_10k_calls_per_minute_no_dropped_rows(db_engine):
    tag = uuid.uuid4().hex[:8]
    log = PgCallLog(lambda: db_engine, flush_interval_s=1.0, batch_size=200)
    await log.start()
    now = datetime.now(UTC)
    lat = []
    gc.collect()  # start from a clean heap, but keep GC on: its pauses are real (ADR 0008)
    for i in range(10_000):
        t = time.perf_counter()
        await log.record(rec(f"load_{tag}_{i % 50}", ts=now - timedelta(milliseconds=6 * i)))
        lat.append(time.perf_counter() - t)
        if i % 500 == 0:
            await asyncio.sleep(0)  # let the flusher run, as a live server would
    await log.stop()
    async with db_engine.connect() as conn:
        n = (await conn.execute(text("SELECT count(*) FROM tool_call WHERE tool LIKE :p"),
                                {"p": f"load_{tag}_%"})).scalar_one()
    assert n == 10_000 and log.dropped == 0
    p99 = statistics.quantiles(lat, n=100)[98]
    assert p99 < 0.001, f"record() p99 {p99 * 1000:.3f} ms"
    # record() itself does no I/O; the max is bounded by a GC pass, not by the writer.
    assert max(lat) < 0.05, f"record() #{lat.index(max(lat))} blocked {max(lat) * 1000:.2f} ms"


async def test_nul_in_hallucinated_name_does_not_block_the_log(db_engine):
    tag = uuid.uuid4().hex[:8]
    log = PgCallLog(lambda: db_engine)
    now = datetime.now(UTC)
    await log.record(rec(f"bad\x00{tag}" + "x" * 5000, ts=now, status="hallucinated"))
    await log.record(rec(f"good_{tag}", ts=now))
    assert await log.flush() == 2 and log.pending == 0 and log.rejected == 0
    async with db_engine.connect() as conn:
        tools = (await conn.execute(text("SELECT tool FROM tool_call WHERE tool LIKE :p"),
                                    {"p": f"%{tag}%"})).scalars().all()
    assert f"good_{tag}" in tools
    bad = next(t for t in tools if t.startswith("bad"))
    assert "\x00" not in bad and len(bad) <= 200


async def test_row_postgres_rejects_is_dropped_not_retried_forever(db_engine):
    tag = uuid.uuid4().hex[:8]
    log = PgCallLog(lambda: db_engine)
    now = datetime.now(UTC)
    await log.record(rec(f"over_{tag}", ts=now, ms=2**40))  # out of int range: DataError
    await log.record(rec(f"after_{tag}", ts=now))
    assert await log.flush() == 1
    assert log.pending == 0 and log.rejected == 1
    assert await log.flush() == 0  # nothing left to retry
    async with db_engine.connect() as conn:
        n = (await conn.execute(text("SELECT count(*) FROM tool_call WHERE tool = :t"),
                                {"t": f"after_{tag}"})).scalar_one()
    assert n == 1


async def test_connection_error_keeps_rows_queued():
    def broken():
        raise ConnectionError("db down")

    log = PgCallLog(broken)
    await log.record(rec("q", ts=datetime.now(UTC)))
    with pytest.raises(ConnectionError):
        await log.flush()
    assert log.pending == 1 and log.rejected == 0


async def test_usage_excludes_eval_and_failed_names(db_engine):
    tag = uuid.uuid4().hex[:8]
    log = PgCallLog(lambda: db_engine)
    now = datetime.now(UTC)
    await log.record(rec(f"u_{tag}", ts=now))
    await log.record(rec(f"u_{tag}", ts=now, eval_run_id="ev"))
    await log.record(rec(f"h_{tag}", ts=now, status="hallucinated"))
    usage = await log.usage(now - timedelta(minutes=1))  # flushes first
    assert len(usage[f"u_{tag}"]) == 1 and f"h_{tag}" not in usage


async def test_partitions_ahead_and_default_empty(db_engine):
    names = await ensure_partitions(db_engine, 3)
    assert len(names) == 4 and all(n.startswith("tool_call_y") for n in names)
    assert await ensure_partitions(db_engine, 3) == names  # idempotent
    async with db_engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM tool_call_default"))
                ).scalar_one() == 0


async def test_stats_and_cli(db_engine, db_settings, monkeypatch):
    tag = uuid.uuid4().hex[:8]
    log = PgCallLog(lambda: db_engine)
    now = datetime.now(UTC)
    for i in range(20):
        await log.record(rec(f"s_{tag}", ts=now, family="claude-code", ms=10 + i))
    await log.record(rec(f"s_{tag}", ts=now, status="error", family="claude-code"))
    await log.flush()
    st = await collect(db_engine, now - timedelta(minutes=5), limit=500)
    top = {r["tool"]: r for r in st.top_tools}
    assert top[f"s_{tag}"]["calls"] == 21 and top[f"s_{tag}"]["errors"] == 1
    fam = {r["client_family"]: r for r in st.by_family}
    assert fam["claude-code"]["p95_ms"] >= fam["claude-code"]["p50_ms"] > 0

    import selfmcp_server.app as app_mod
    from selfmcp_server.cli import build_cli

    monkeypatch.setattr(app_mod, "DEFAULT_MODULES", ("selfmcp_server.calllog",))
    cli = build_cli(db_settings)
    r = await asyncio.to_thread(CliRunner().invoke, cli,
                                ["stats", "--since", "1h", "--limit", "500"])
    assert r.exit_code == 0, r.output
    assert f"s_{tag}" in r.output and "p95" in r.output
    r = await asyncio.to_thread(CliRunner().invoke, cli, ["calllog", "ensure-partitions"])
    assert r.exit_code == 0 and "tool_call_y" in r.output


async def test_no_arg_values_anywhere_in_db(db_settings, monkeypatch, support):
    """Planted argument values must not appear in any table after calls of every kind."""
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    monkeypatch.setenv("SELFMCP_GATEWAY_SOFT_DEADLINE_S", "0.2")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    planted = [f"PLANTED-{uuid.uuid4().hex}" for _ in range(6)]

    async def quiet(args, ctx):
        await asyncio.sleep(float(args.get("wait", 0)))
        return ToolResult.text("done")

    ns = "p" + uuid.uuid4().hex[:6]
    ref = f"{ns}/secret"  # named after the upstream, so bound to it (deny by default)
    support.write_dev_env(db_settings.data_dir, {ref: planted[5]})
    prov = StaticToolProvider(ns, [tool_def("read_it", effect="read", secret_slots=("/key",)),
                                   tool_def("send_it", effect=None)],
                              handlers={"read_it": quiet, "send_it": quiet})

    def extra(ctx):
        ctx.provide("catalog", support.PgTestCatalog(lambda: ctx.engine))
        ctx.add_builtin_provider(prov)

    async with support.Harness(db_settings, extra=[extra]) as h:
        d, ctx = h.dispatcher, call_context(principal(eval_run_id=None))
        assert (await d.dispatch(f"{ns}__read_it", {"q": planted[0]}, ctx)).status == "ok"
        assert (await d.dispatch(f"{ns}__send_it", {"q": planted[1]}, ctx)).status \
            == "pending_confirmation"
        out = await d.dispatch(f"{ns}__read_it", {"q": planted[2], "wait": 0.6}, ctx)
        assert out.status == "running"
        assert (await d.dispatch(f"{ns}__nope_{planted[3]}", {"q": planted[3]}, ctx)).status \
            == "hallucinated"
        assert (await d.dispatch(f"{ns}__read_it", {"q": {"$secret": ref}}, ctx)
                ).status == "denied"
        assert (await d.dispatch(f"{ns}__read_it", {"key": {"$secret": ref},
                                                    "q": planted[4]}, ctx)).status == "ok"
        await d.jobs.wait_all()
        await h.services.calllog.flush()

        async with h.ctx.engine.connect() as conn:
            tables = (await conn.execute(text(
                "SELECT quote_ident(table_schema) || '.' || quote_ident(table_name) FROM "
                "information_schema.tables WHERE table_schema NOT IN "
                "('pg_catalog', 'information_schema') AND table_type = 'BASE TABLE'"))
            ).scalars().all()
            dump = []
            for t in tables:
                rows = (await conn.execute(text(f"SELECT t::text FROM {t} t"))).scalars().all()
                dump += rows
        blob = "\n".join(dump)
        assert f"{ns}__read_it" in blob  # the scan does see the call log rows
        for value in planted[:3] + planted[4:]:
            assert value not in blob and value.encode().hex() not in blob
        # A hallucinated *name* is logged (it is the tool field), but never its args.
        assert blob.count(planted[3]) == blob.count(f"nope_{planted[3]}")


async def test_nul_from_upstream_does_not_break_job_or_upstream_state(db_engine):
    from selfmcp_server.gateway.store import JobRecord, PgGatewayStore, UpstreamRecord

    store = PgGatewayStore(lambda: db_engine)
    tag = uuid.uuid4().hex[:6]
    now = datetime.now(UTC)
    await store.create_job(JobRecord(id=f"j_{tag}", call_id="c", exposed_name="x__y",
                                     connection_id=None, status="running", created_at=now,
                                     expires_at=now + timedelta(hours=1)))
    await store.finish_job(f"j_{tag}", "error", result={"content": [
        {"type": "text", "text": "a\x00b"}], "k\x00": 1}, error="bad\x00err", finished_at=now)
    job = await store.get_job(f"j_{tag}")
    assert job.status == "error" and "\x00" not in job.error
    assert job.result["content"][0]["text"] == "a\ufffdb"
    uid = f"u_n{tag}"
    await store.upsert_upstream(UpstreamRecord(id=uid, ns=f"n{tag}", kind="remote", url="u"))
    await store.set_upstream_state(uid, "error", "boom\x00" * 1000)
    rec = next(u for u in await store.upstreams() if u.id == uid)
    assert rec.state == "error" and "\x00" not in rec.last_error and len(rec.last_error) <= 2000


async def test_pg_outbox_expiry_is_atomic_and_approve_sends_once(db_settings, monkeypatch,
                                                                  support):
    from selfmcp_core.contracts import Approval
    from selfmcp_server.modules.outbox.service import DraftExpired, DraftNotPending

    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    sent = []

    async def send(args, ctx):
        sent.append(args)
        return ToolResult.text("sent")

    ns = "o" + uuid.uuid4().hex[:6]
    prov = StaticToolProvider(ns, [tool_def("send_it", effect=None)], handlers={"send_it": send})

    def extra(ctx):
        ctx.provide("catalog", support.PgTestCatalog(lambda: ctx.engine))
        ctx.add_builtin_provider(prov)

    async with support.Harness(db_settings, extra=[extra]) as h:
        d, ob = h.dispatcher, h.services.outbox
        late = (await d.dispatch(f"{ns}__send_it", {"t": 1}, call_context())).draft_id
        async with h.ctx.engine.begin() as conn:
            await conn.execute(text("UPDATE outbox SET expires_at = now() - interval '1 s' "
                                    "WHERE id = :i"), {"i": late})
        now = ob.clock.now()
        assert not await ob.store.transition(late, "pending", "sending", not_expired_at=now)
        with pytest.raises(DraftExpired):
            await ob.approve(late, Approval("cli", "o", now))
        assert sent == [] and (await ob.store.get(late)).status == "expired"

        ok = (await d.dispatch(f"{ns}__send_it", {"t": 2}, call_context())).draft_id
        await ob.approve(ok, Approval("cli", "o", ob.clock.now()))
        with pytest.raises(DraftNotPending):
            await ob.approve(ok, Approval("cli", "o", ob.clock.now()))
        assert sent == [{"t": 2}] and (await ob.get(ok)).status == "sent"


class _CommitThenFail:
    """Commits for real, then fails on the way out: a lost commit reply."""

    def __init__(self, engine, fails):
        self.engine, self.fails = engine, fails

    def begin(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def cm():
            async with self.engine.begin() as conn:
                yield conn
            if self.fails:
                self.fails -= 1
                raise ConnectionError("connection lost after commit")
        return cm()


async def test_batch_requeued_after_commit_is_written_once(db_engine):
    """ADR 0073 #5: a batch re-queued after Postgres committed it is not duplicated."""
    tag = uuid.uuid4().hex[:8]
    flaky = _CommitThenFail(db_engine, fails=1)
    log = PgCallLog(lambda: flaky)
    now = datetime.now(UTC)
    for i in range(3):
        await log.record(rec(f"dup_{tag}_{i}", ts=now))
    with pytest.raises(ConnectionError):
        await log.flush()
    assert log.pending == 3  # kept, the writer cannot know the commit happened
    await log.flush()
    assert log.pending == 0
    async with db_engine.connect() as conn:
        n = (await conn.execute(text("SELECT count(*) FROM tool_call WHERE tool LIKE :p"),
                                {"p": f"dup_{tag}_%"})).scalar_one()
        keys = (await conn.execute(text(
            "SELECT count(DISTINCT write_key) FROM tool_call WHERE tool LIKE :p"),
            {"p": f"dup_{tag}_%"})).scalar_one()
    assert n == 3 and keys == 3

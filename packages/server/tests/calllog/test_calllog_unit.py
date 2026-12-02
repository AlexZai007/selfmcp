import stat
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from selfmcp_core.contracts import CallRecord
from selfmcp_core.scrub import Scrubber
from selfmcp_server.calllog.hashing import ArgsHasher, canonical_json, load_or_create_key
from selfmcp_server.calllog.stats import parse_since
from selfmcp_server.calllog.writer import MemoryCallLog, PgCallLog, scrub_record

NOW = datetime(2026, 6, 1, tzinfo=UTC)


def rec(tool="ns__t", *, status="ok", eval_run_id=None, ts=NOW, **kw):
    return CallRecord(ts=ts, call_id="c_1", client_connection_id=uuid.uuid4(),
                      client_family="codex", client_mode="compact",
                      protocol_version="2026-07-28", tool=tool, upstream="u_ns",
                      tier="catalog", via="call_tool", args_hash=b"\0" * 32, args_size=2,
                      duration_ms=5, status=status, eval_run_id=eval_run_id, **kw)


def test_hash_is_canonical_keyed_and_refs_only():
    h = ArgsHasher(b"k" * 32)
    a, size = h.digest({"b": 1, "a": {"$secret": "x/y"}})
    b, _ = h.digest({"a": {"$secret": "x/y"}, "b": 1})
    assert a == b and len(a) == 32 and size == len(canonical_json({"a": {"$secret": "x/y"},
                                                                    "b": 1}))
    assert ArgsHasher(b"j" * 32).digest({"b": 1})[0] != h.digest({"b": 1})[0]
    with pytest.raises(ValueError):
        ArgsHasher(b"short")


def test_key_file_created_private(tmp_path):
    p = tmp_path / "s" / "calllog.key"
    k1 = load_or_create_key(p)
    assert load_or_create_key(p) == k1 and len(k1) == 32
    if hasattr(stat, "S_IMODE") and not str(tmp_path).startswith("C:"):
        assert stat.S_IMODE(p.stat().st_mode) & 0o077 == 0


def test_scrub_record_scrubs_every_string():
    s = Scrubber(["planted-secret-1"])
    row = scrub_record(rec(tool="x planted-secret-1", error_code="e planted-secret-1",
                           normalize_fixes=["f planted-secret-1"]), s)
    assert "planted-secret-1" not in repr(row)


async def test_memory_usage_excludes_eval_denied_hallucinated():
    log = MemoryCallLog()
    await log.record(rec("a"))
    await log.record(rec("a", eval_run_id="ev1"))
    await log.record(rec("b", status="hallucinated"))
    await log.record(rec("c", status="denied"))
    await log.record(rec("d", ts=NOW - timedelta(days=30)))
    assert await log.usage(NOW - timedelta(days=1)) == {"a": [NOW]}


class _DeadEngine:
    def begin(self):
        raise ConnectionError("db down")


async def test_record_never_blocks_even_when_db_is_down():
    log = PgCallLog(lambda: _DeadEngine(), flush_interval_s=0.05, batch_size=10,
                    max_buffer=1000)
    worst = 0.0
    for i in range(1500):
        t = time.perf_counter()
        await log.record(rec(f"t{i}"))
        worst = max(worst, time.perf_counter() - t)
    assert worst < 0.005
    with pytest.raises(ConnectionError):
        await log.flush()
    assert log.pending == 1000 and log.dropped == 500  # bounded, oldest dropped
    await log.stop()


@pytest.mark.parametrize(("v", "want"), [("7d", timedelta(days=7)), ("24h", timedelta(hours=24)),
                                         ("30m", timedelta(minutes=30)),
                                         ("2w", timedelta(weeks=2))])
def test_parse_since(v, want):
    assert parse_since(v) == want


def test_parse_since_bad():
    with pytest.raises(ValueError):
        parse_since("soon")

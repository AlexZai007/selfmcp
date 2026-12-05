"""ADR 0095: pasting a catalog package (or the panel's catalog button, which pastes the
id) resolves to the reviewed, pinned catalog entry; it used to match nothing ("cannot
install this source yet") or an unpinned community draft whose install always failed."""

from __future__ import annotations

import pytest

from selfmcp_server.connectors.module import real_infer

pytestmark = pytest.mark.m2a


@pytest.mark.parametrize("text", ["time", "uvx mcp-server-time", "mcp-server-time"])
def test_catalog_paste_is_the_pinned_entry(text: str) -> None:
    (item,) = real_infer()(text, "owner")
    inf = getattr(item, "inference", item)
    assert inf.outcome == "draft" and inf.catalog_id == "time"
    src = inf.manifest.source
    assert (src.kind, src.identifier, src.lock) == ("pypi", "mcp-server-time", "time.lock")
    assert src.version  # pinned: the orchestrator refuses an unpinned package


def test_unknown_bare_word_is_still_ambiguous() -> None:
    (item,) = real_infer()("qz-not-in-catalog", "owner")
    inf = getattr(item, "inference", item)
    assert inf.outcome == "unsupported" and inf.catalog_id is None


async def test_unpinned_package_install_says_how_to_fix() -> None:
    from selfmcp_server.connectors.runner import RunnerError, RunnerOrchestrator

    r = RunnerOrchestrator.__new__(RunnerOrchestrator)
    r.lock_files, r.sources = None, None  # type: ignore[assignment]
    with pytest.raises(RunnerError, match="no pinned version"):
        await r.install("u_x", {"id": "x", "source": {"kind": "pypi", "identifier": "x"}})

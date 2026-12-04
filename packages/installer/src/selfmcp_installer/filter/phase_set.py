"""Phase 7 "filter" for the daemon (ADR 0067). OCR is fetched lazily (``ensure_ocr``) only
when undecided images exist; ``ctx.extra["ocr_loader"]`` replaces it in tests."""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

from selfmcp_installer.contracts.phase import Phase
from selfmcp_installer.filter.ocr import ensure_ocr
from selfmcp_installer.filter.phase import FilterPhase
from selfmcp_installer.upload.runtime import Runtime

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext


def filter_phase(ctx: FlowContext) -> FilterPhase:
    rt = Runtime.of(ctx)
    loader = rt.opt("ocr_loader") or functools.partial(ensure_ocr,
                                                         progress=rt.ctx.home.log)
    return FilterPhase(rt.env, rt.selfmcp_dir, reader=rt.reader_factory, ocr_loader=loader)


def phases(ctx: FlowContext) -> list[Phase]:
    return [filter_phase(ctx)]

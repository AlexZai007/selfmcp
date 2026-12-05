"""G11: a guest upload's stored type comes from its bytes, never from the declared MIME."""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from selfmcp_server.guest_front.server import GuestFrontServer, looks_active, sniff_mime

pytestmark = pytest.mark.m7

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def test_sniffed_type_ignores_the_declared_one() -> None:
    assert sniff_mime(PNG) == "image/png"
    assert sniff_mime(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert sniff_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_mime(b"%PDF-1.7\n...") == "application/octet-stream"  # no inline PDF
    assert sniff_mime(b"plain words") == "application/octet-stream"


@pytest.mark.parametrize("data", [
    b"<!DOCTYPE html><p>x", b"\xef\xbb\xbf  <html><script>1</script>", b"<svg onload=x>",
    b"MZ\x90\x00", b"\x7fELF\x02", b"#!/bin/sh\necho", b"\n\n<SCRIPT>alert(1)</SCRIPT>"])
def test_active_content_is_recognised(data: bytes) -> None:
    assert looks_active(data)


def test_ordinary_content_is_not_active() -> None:
    assert not looks_active(PNG) and not looks_active(b"# Notes\nsome <b>html</b> later")


@dataclass
class _Rec:
    id: str
    name: str
    size: int
    mime: str


class _Files:
    def __init__(self) -> None:
        self.put_mimes: list[str] = []

    async def put(self, data: bytes, *, mime: str, name: str, principal_id: str) -> _Rec:
        self.put_mimes.append(mime)
        return _Rec("f_1", name, len(data), mime)

    async def save(self, fid: str) -> _Rec:
        return _Rec(fid, "x.png", 1, self.put_mimes[-1])


async def test_upload_stores_the_sniffed_type_and_refuses_markup() -> None:
    from selfmcp_core.contracts.spaces import LinkQuota

    files = _Files()

    class _Scope:
        quota = LinkQuota()
        file_ids: tuple[str, ...] = ()

    class _M7:
        async def add_file(self, space_id: Any, fid: str) -> bool:
            return True

    srv = GuestFrontServer(lambda: None, public_url="http://x")
    srv.m7 = _M7()  # type: ignore[assignment]
    gr: Any = type("GR", (), {"link": type("L", (), {"id": uuid.uuid4(),
                                                      "space_id": uuid.uuid4()})(),
                              "principal": type("P", (), {"principal_id": "guest:1"})()})()
    html_as_png = base64.b64encode(b"<html><script>alert(1)</script>").decode()
    r = await srv.files_upload(gr, _Scope(), files, {"name": "x.png", "mime": "image/png",
                                                     "content_base64": html_as_png})
    assert r.is_error and r.structured["error"] == "file_type_not_allowed"
    pdf_as_png = base64.b64encode(b"%PDF-1.7 trailer").decode()
    r = await srv.files_upload(gr, _Scope(), files, {"name": "x.png", "mime": "image/png",
                                                     "content_base64": pdf_as_png})
    assert not r.is_error and files.put_mimes[-1] == "application/octet-stream"
    r = await srv.files_upload(gr, _Scope(), files, {
        "name": "y.png", "mime": "text/plain", "content_base64": base64.b64encode(PNG).decode()})
    assert not r.is_error and files.put_mimes[-1] == "image/png"

    class _Full(_Scope):
        quota = LinkQuota(files_bytes=10)
        file_ids = ("f_1",)

    async def get(fid: str) -> _Rec:
        return _Rec(fid, "old.bin", 8, "application/octet-stream")

    files.get = get  # type: ignore[attr-defined]
    r = await srv.files_upload(gr, _Full(), files, {
        "name": "z.png", "content_base64": base64.b64encode(PNG).decode()})
    assert r.is_error and r.structured["error"] == "quota_exceeded"  # from stored sizes


def test_quota_book_sweeps_idle_windows() -> None:
    from selfmcp_server.guest_front.quota import DAY, QuotaBook

    now = [1000.0]
    book = QuotaBook(clock=lambda: now[0])
    a, b = uuid.uuid4(), uuid.uuid4()
    book.add(a, "calls")
    book.add(b, "calls")
    book.pending[b] = []
    now[0] += DAY + 1
    book.add(a, "calls")
    assert book.sweep() == 1  # b's window is idle for a day, a's is live
    assert (b, "calls") not in book._w and b not in book.pending
    with pytest.raises(ValueError):
        book.check(a, "files", 10, 2 * DAY)

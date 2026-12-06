"""Identity-document images and the lazy OCR extra (ARCH §13.6, O8). Real OCR runs only
where the ``ocr`` extra is installed (never in CI or ``uv sync``); the decision logic is
covered with a fake engine."""

import importlib.util
import io
import tomllib
from pathlib import Path

import pytest
from PIL import Image

from selfmcp_installer.filter import check_image, check_images, ensure_ocr, install_command
from selfmcp_installer.filter.images import DOCUMENT_AT, REVIEW_AT, decide, thumbnail
from selfmcp_installer.filter.ocr import OCR_REQUIREMENTS
from selfmcp_installer.testing import fixtures_root

pytestmark = [pytest.mark.m5, pytest.mark.fixtures]

OCR_TEXT = {
    "passport_specimen": "PASSPORT / PASSEPORT\nSurname SPECIMEN\nP<UTOSPECIMEN<<ABCDEF<<<<",
    "id_card_specimen": "IDENTITY CARD\nUTO\nI<UTO1A2B3C4D5<<<<<<<<<<<<<<<",
    "id_card_photo": "IDENTITY CARD\nUTO\nI<UTO9Z8Y7X6W5<<<<<<<<<<<<<<<",
    "heic_stub": "",
    "photo": "",
}


class FakeOcr:
    def __init__(self, by_bytes):
        self.by_bytes = by_bytes
        self.calls = 0

    def text(self, image: bytes) -> str:
        self.calls += 1
        return self.by_bytes[image]


def _items(fx):
    rows = fx.expected["images"]
    return rows, [("vaults/Notes/Attachments/" + Path(r["file"]).name,
                   fx.path(r["file"]).read_bytes()) for r in rows]


def test_heuristics_without_ocr(home):
    fx, _, _ = home
    rows, items = _items(fx)
    loads = []
    got = check_images(items, ocr_loader=lambda n: loads.append(n))
    assert [v.decision for v in got] == [r["expect_without_ocr"] for r in rows]
    undecided = sum(r["expect_without_ocr"] != "document" for r in rows)
    assert loads == [undecided]  # asked for once, for every image not already a document
    heic = next(v for v, r in zip(got, rows, strict=True) if r["generator"] == "heic_stub")
    assert heic.decision == "review" and any("could not open" in x for x in heic.reasons)


def test_with_ocr_documents_are_found(home):
    fx, _, _ = home
    rows, items = _items(fx)
    engine = FakeOcr({data: OCR_TEXT[r["generator"]] for r, (_, data) in zip(
        rows, items, strict=True)})
    got = check_images(items, ocr_loader=lambda n: engine)
    assert [v.decision for v in got] == [r["expect"] for r in rows]
    # every image but the sure document is read: an unnamed camera photo of a card has
    # no telling name or shape (review WS-Scan+Filter)
    assert engine.calls == sum(r["expect_without_ocr"] != "document" for r in rows)
    assert all(v.ocr_used == (r["expect_without_ocr"] != "document")
               for v, r in zip(got, rows, strict=True))
    det = got[1].detection()
    assert det is not None and det.detector == "image_ocr" and not det.report_only


def test_no_candidates_no_ocr_fetch(home):
    fx, _, _ = home
    rows, items = _items(fx)
    sure = [it for it, r in zip(items, rows, strict=True)
            if r["expect_without_ocr"] == "document"]
    called = []
    assert {v.decision for v in check_images(sure, ocr_loader=called.append)} == {"document"}
    assert called == []
    assert check_images([], ocr_loader=called.append) == [] and called == []


def test_ocr_limit_reads_the_likeliest_first(home, monkeypatch):
    from selfmcp_installer.filter import images as images_mod

    fx, _, _ = home
    rows, items = _items(fx)
    monkeypatch.setattr(images_mod, "MAX_OCR_IMAGES", 1)
    engine = FakeOcr({data: OCR_TEXT[r["generator"]] for r, (_, data) in zip(
        rows, items, strict=True)})
    got = check_images(items, ocr_loader=lambda n: engine)
    assert engine.calls == 1
    (read,) = [v for v in got if v.ocr_used]
    assert read.score >= max(v.score for v in got if not v.ocr_used
                             and v.decision != "document")


def test_plan_images_and_review_detection(home):
    from selfmcp_installer.filter import run_filter

    _fx, reader, res = home
    plan = run_filter(res, reader)
    by = {Path(i.rel).name: i for i in plan.images}
    assert set(by) == {"passport-scan.png", "IMG_0042.jpg", "IMG_1235.HEIC"}
    assert by["passport-scan.png"].move and not by["IMG_0042.jpg"].move
    review = by["IMG_0042.jpg"].verdict.detection()
    assert review is not None and review.report_only
    assert plan.summary().images_review == 2


def test_scores_and_bad_bytes():
    assert decide(DOCUMENT_AT) == "document" and decide(REVIEW_AT) == "review"
    assert decide(REVIEW_AT - 0.01) == "none"
    v = check_image("vaults/N/scans/passport-copy.heic", b"not an image")
    assert v.decision == "document" and v.score >= DOCUMENT_AT
    assert check_image("vaults/N/cat.png", None).decision == "none"


def test_thumbnail_small_png():
    buf = io.BytesIO()
    Image.new("RGB", (1200, 800), (10, 20, 30)).save(buf, "PNG")
    out = thumbnail(buf.getvalue())
    assert out is not None
    with Image.open(io.BytesIO(out)) as im:
        assert max(im.size) <= 256 and im.format == "PNG"
    assert thumbnail(b"junk") is None


def test_ensure_ocr_installs_only_on_need():
    runs, lines = [], []
    state = {"installed": False}

    def run(cmd):
        runs.append(list(cmd))
        state["installed"] = True
        return 0

    def loader():
        return FakeOcr({}) if state["installed"] else None

    assert ensure_ocr(0, run=run, uv="/u/uv", loader=loader) is None and runs == []
    engine = ensure_ocr(2, run=run, uv="/u/uv", loader=loader, progress=lines.append)
    assert engine is not None and len(runs) == 1
    assert runs[0][:4] == ["/u/uv", "pip", "install", "--python"]
    assert ensure_ocr(2, run=run, uv="/u/uv", loader=loader) is not None
    assert len(runs) == 1  # already importable: no second install
    assert lines and "OCR" in lines[0]


def test_ocr_goes_to_its_own_folder_never_into_the_installer_env(tmp_path, monkeypatch):
    """Installing into the ``uvx`` env made later ``uvx`` runs reuse that env, so a rerun
    ran old installer code (first real install, 2026-12-06)."""
    import sys

    from selfmcp_installer.filter.ocr import ocr_target

    target = ocr_target(tmp_path)
    assert target.parent == tmp_path / "ocr" and target.name.startswith("py3.")
    runs = []

    def run(cmd):
        runs.append(list(cmd))
        target.mkdir(parents=True)
        return 0

    monkeypatch.setattr(sys, "path", list(sys.path))
    got = ensure_ocr(1, run=run, uv="/u/uv", target=target,
                     loader=lambda: FakeOcr({}) if str(target) in sys.path else None)
    assert got is not None
    (cmd,) = runs
    assert cmd[cmd.index("--target") + 1] == str(target)
    assert sys.path[-1] == str(target)  # appended: the installer's own packages win


def test_reruns_get_the_current_installer_code():
    root = fixtures_root().parents[2]
    uv = tomllib.loads((root / "packages" / "installer" / "pyproject.toml").read_text(
        encoding="utf-8"))["tool"]["uv"]["cache-keys"]
    assert {"file": "src/**/*.py"} in uv and {"git": {"commit": True}} in uv
    assert "--refresh-package selfmcp-installer" in (root / "install.sh").read_text()


def test_ensure_ocr_failure_falls_back_to_review():
    lines = []
    assert ensure_ocr(1, run=lambda c: 1, uv="/u/uv", loader=lambda: None,
                      progress=lines.append) is None
    assert "manual review" in lines[-1]
    assert ensure_ocr(1, run=lambda c: 0, uv=None, loader=lambda: None,
                      progress=lines.append) is None or "uv not found" in lines[-1]


def test_install_command_matches_the_locked_extra():
    pyproject = fixtures_root().parents[2] / "packages" / "installer" / "pyproject.toml"
    extra = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "optional-dependencies"]["ocr"]
    assert sorted(OCR_REQUIREMENTS) == sorted(extra)
    assert install_command("uv", "/py")[-len(extra):] == list(OCR_REQUIREMENTS)


@pytest.mark.skipif(importlib.util.find_spec("rapidocr") is None,
                    reason="lazy ocr extra not installed (never in CI)")
def test_real_ocr_on_the_specimen(home):  # pragma: no cover - manual runs only
    from selfmcp_installer.filter.ocr import load_ocr

    fx, _, _ = home
    _rows, items = _items(fx)
    got = check_images(items, ocr_loader=lambda n: load_ocr())
    assert got[0].decision == "document"


def test_placeholder_and_oversize_images_go_to_review_unread(home, monkeypatch):
    from selfmcp_installer.filter import plan as plan_mod
    from selfmcp_installer.filter import run_filter
    from selfmcp_installer.scan import HostReader

    fx, _, res = home
    photo = next(f for f in res.images() if f.source_path.name == "sunset.jpg")
    heic = next(f for f in res.images() if f.source_path.suffix == ".HEIC")
    reader = HostReader(os=fx.os, placeholder=lambda p: p == photo.source_path)
    monkeypatch.setattr(plan_mod, "MAX_IMAGE_BYTES", heic.source_path.stat().st_size - 1)
    plan = run_filter(res, reader)
    by = {Path(i.rel).name: i for i in plan.images}
    assert by["sunset.jpg"].verdict.decision == "review" and not by["sunset.jpg"].move
    assert "placeholder" in by["sunset.jpg"].verdict.reasons[0]
    assert photo.source_path not in reader.opened
    big = [i for i in plan.images if "too large" in " ".join(i.verdict.reasons)]
    assert big and all(Path(i.path) not in reader.opened for i in big)
    hashed = {r for r, _ in plan.image_hashes}
    assert photo.payload["rel"] not in hashed
    assert not {i.rel for i in big} & hashed

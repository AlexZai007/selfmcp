"""Identity-document check for images (ARCH §13.6).

Heuristics first (file and folder names, ID-1 / passport-page aspect, camera EXIF, large
flat background). A file the heuristics cannot open (HEIC without ``pillow-heif``, a
broken file) is at least ``review``. When the OCR extra is present, every image the
heuristics did not already mark ``document`` is read (MRZ lines, document words): a camera
photo of a passport has no telling name or shape. ``score >= 0.8`` → ``document``
(moved to the vault as a ``document`` item); ``0.4 <= score < 0.8`` → ``review`` (local
thumbnail, the owner decides); below → ``none``.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal

from selfmcp_installer.contracts.redaction import Detection
from selfmcp_installer.filter.ocr import OcrEngine, register_heif

Decision = Literal["document", "review", "none"]
DOCUMENT_AT = 0.8
REVIEW_AT = 0.4
# OCR reads at most this many images per run, highest heuristic score first (CPU time:
# about a second each); the rest keep their heuristic decision.
MAX_OCR_IMAGES = 2000

ID1_RATIO = 85.60 / 53.98       # bank cards, ID cards, driving licences
PASSPORT_RATIO = 125.0 / 88.0   # passport data page (also close to A4 scans)
RATIO_TOLERANCE = 0.03

_STRONG = re.compile(
    r"(?i)(passport|паспорт|pasport|id[-_ ]?card|identity|ausweis|driver|licen[cs]e|"
    r"права|снилс|snils|\binn\b|инн|\bssn\b|residence|permit|visa|удостоверен|"
    r"(^|[^a-z])id([^a-z]|$))")
_WEAK = re.compile(r"(?i)(scan|скан|document|документ|docs?\b|copy|копия)")
_MRZ = re.compile(r"(?m)^[A-Z0-9<]{2}[A-Z<]{3}[A-Z0-9<]{10,}$|<<")
_DOC_WORDS = re.compile(
    r"(?i)(passport|passeport|identity card|carte d'identit|date of birth|date of expiry|"
    r"nationality|surname|given names|паспорт|фамилия|дата рождения|driver|licen[cs]e)")


@dataclass(frozen=True)
class ImageVerdict:
    rel: str
    score: float
    decision: Decision
    reasons: tuple[str, ...] = field(default=())
    ocr_used: bool = False

    def detection(self) -> Detection | None:
        """The filter's ``Detection`` for a document or review image (whole file)."""
        if self.decision == "none":
            return None
        return Detection(self.rel, 0, 1, "identity_document",
                         "image_ocr" if self.ocr_used else "image_heuristic",
                         score=self.score, report_only=self.decision == "review")


def decide(score: float) -> Decision:
    return "document" if score >= DOCUMENT_AT else "review" if score >= REVIEW_AT else "none"


@dataclass(frozen=True)
class _Pixels:
    ratio: float | None
    camera: bool
    flat: float  # share of pixels near the most common colour (0..1)


def _pixels(data: bytes) -> _Pixels | None:
    from PIL import Image, UnidentifiedImageError

    register_heif()
    try:
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
            exif = im.getexif()
            camera = bool(exif.get(0x010F) or exif.get(0x0110))  # Make / Model
            small = im.convert("L").resize((64, 64))
            hist = small.histogram()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None
    if not w or not h:
        return None
    peak = max(range(256), key=lambda i: hist[i])
    near = sum(hist[max(0, peak - 12):peak + 13])
    return _Pixels(max(w, h) / min(w, h), camera, near / (64 * 64))


def heuristic_score(rel: str, data: bytes | None) -> tuple[float, list[str]]:
    p = PurePosixPath(rel)
    score, reasons = 0.0, []
    if _STRONG.search(p.stem):
        score += 0.5
        reasons.append("document word in the file name")
    if _WEAK.search(p.stem):
        score += 0.2
        reasons.append("scan word in the file name")
    if any(_STRONG.search(part) or _WEAK.search(part) for part in p.parts[:-1]):
        score += 0.1
        reasons.append("document folder")
    px = _pixels(data) if data else None
    if data and px is None:
        score = max(score, REVIEW_AT)
        reasons.append("could not open the image here; check it yourself")
    if px is not None:
        if px.ratio is not None and any(abs(px.ratio - r) / r <= RATIO_TOLERANCE
                                        for r in (ID1_RATIO, PASSPORT_RATIO)):
            score += 0.3
            reasons.append("card or passport-page shape")
        if px.flat >= 0.4:
            score += 0.1
            reasons.append("flat background like a scan")
        if px.camera:
            score -= 0.15
            reasons.append("camera photo")
        elif p.suffix.lower() in (".jpg", ".jpeg", ".heic"):
            score += 0.1
            reasons.append("no camera data")
    return max(0.0, min(1.0, score)), reasons


def ocr_score(text: str) -> tuple[float, list[str]]:
    score, reasons = 0.0, []
    if _MRZ.search(text):
        score += 0.5
        reasons.append("machine-readable zone")
    if _DOC_WORDS.search(text):
        score += 0.3
        reasons.append("document words")
    return score, reasons


def check_image(rel: str, data: bytes | None, ocr: OcrEngine | None = None) -> ImageVerdict:
    score, reasons = heuristic_score(rel, data)
    used = False
    if ocr is not None and data and score < DOCUMENT_AT:
        try:
            text = ocr.text(data)
        except Exception:  # one bad image must not stop the filter
            text = ""
        used = True
        extra, why = ocr_score(text)
        score, reasons = min(1.0, score + extra), reasons + why
    score = round(score, 3)  # 0.5 + 0.2 + 0.1 must reach 0.8
    return ImageVerdict(rel, score, decide(score), tuple(reasons), used)


def _ocr_order(verdicts: list[ImageVerdict], items: list[tuple[str, bytes | None]]
               ) -> list[int]:
    """Indexes of the images OCR reads: not already a document, bytes at hand; highest
    heuristic score first, at most ``MAX_OCR_IMAGES``."""
    idx = [k for k, (v, (_r, data)) in enumerate(zip(verdicts, items, strict=True))
           if data and v.decision != "document"]
    idx.sort(key=lambda k: -verdicts[k].score)
    return idx[:MAX_OCR_IMAGES]


def ocr_candidates(verdicts: list[ImageVerdict],
                   items: list[tuple[str, bytes | None]] | None = None) -> int:
    if items is None:
        return sum(1 for v in verdicts if v.decision != "document")
    return len(_ocr_order(verdicts, items))


def check_images(items: list[tuple[str, bytes | None]], *,
                 ocr_loader: Callable[[int], OcrEngine | None] = lambda _n: None
                 ) -> list[ImageVerdict]:
    """Heuristics for all; then the OCR extra (fetched lazily by ``ocr_loader``, e.g.
    ``functools.partial(ensure_ocr, ...)``) for every image not already a document."""
    first = [check_image(rel, data) for rel, data in items]
    todo = _ocr_order(first, items)
    engine = ocr_loader(len(todo)) if todo else None
    if engine is None:
        return first
    out = list(first)
    for k in todo:
        rel, data = items[k]
        out[k] = check_image(rel, data, engine)
    return out


def thumbnail(data: bytes, size: int = 256) -> bytes | None:
    """A small PNG for the local review screen (never uploaded)."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as src:
            im = src.convert("RGB")
        im.thumbnail((size, size))
        out = io.BytesIO()
        im.save(out, "PNG")
        return out.getvalue()
    except (OSError, ValueError):
        return None

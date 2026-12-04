"""Run the filter over a scan and keep the owner's review as a plan without values.

``run_filter(scan, reader)`` reads every text input and image of a ``ScanResult`` and
returns a ``FilterPlan``: per file its SHA-256 and the detections (offset, length, kind,
detector), per image its verdict, each with a ``move`` flag (confirmed hits and
``document`` images default to moved; entropy-only hits and ``review`` images default to
kept, O20). The plan holds **no secret value**, so it can sit in ``~/.selfmcp/`` across a
resume; the redaction step re-reads the files, checks the hashes and takes the values
from there (``selfmcp_installer.redaction``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from selfmcp_installer.contracts.redaction import REDACTION_MAP_REF, Detection
from selfmcp_installer.contracts.state import FilterSummary
from selfmcp_installer.filter.images import REVIEW_AT, ImageVerdict, check_images
from selfmcp_installer.filter.ocr import OcrEngine
from selfmcp_installer.filter.text import detect
from selfmcp_installer.scan.reader import HostReader, TooLarge
from selfmcp_installer.scan.scanner import ScanResult

PLAN_SCHEMA = "selfmcp.filter-plan/v1"
PLAN_FILE = "filter-plan.json"
# An image bigger than this is not read into memory for the check: it goes to review.
MAX_IMAGE_BYTES = 50 * 1024 * 1024
KIND_LABEL = {
    "api_key": "API key", "aws_key": "AWS key", "bot_token": "Bot token",
    "bearer": "Access token", "password": "Password", "totp_seed": "Two-factor seed",
    "private_key": "Private key", "card": "Card number", "iban": "IBAN",
    "ru_passport": "Passport number", "snils": "SNILS", "inn": "INN",
    "us_ssn": "Social Security number", "high_entropy": "Random-looking text",
    "identity_document": "Identity document image"}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class PlannedHit:
    id: str  # "d<n>": choice value in the review form
    detection: Detection
    move: bool

    def label(self, line: int) -> str:
        """Review line without the value."""
        d = self.detection
        tail = " (looks random; kept unless you tick it)" if d.report_only else ""
        return f"{KIND_LABEL[d.kind]} in {d.path}, line {line}{tail}"[:200]


@dataclass(frozen=True)
class PlannedFile:
    rel: str
    path: str  # absolute, this computer
    sha256: str
    hits: tuple[PlannedHit, ...] = ()
    lines: tuple[int, ...] = ()  # line number of each hit (same order)


@dataclass(frozen=True)
class PlannedImage:
    id: str  # "i<n>"
    rel: str
    path: str
    verdict: ImageVerdict
    move: bool


@dataclass(frozen=True)
class FilterPlan:
    files: tuple[PlannedFile, ...] = ()
    images: tuple[PlannedImage, ...] = ()
    skipped: tuple[str, ...] = field(default=())  # rel paths not read (size, refusal)
    # SHA-256 of every image that was read and checked (rel -> hash); an image missing
    # here (placeholder, too large, unreadable) was never checked and must not be uploaded
    image_hashes: tuple[tuple[str, str], ...] = field(default=())

    # ------------------------------------------------------------- queries
    def hits(self) -> list[PlannedHit]:
        return [h for f in self.files for h in f.hits]

    def moved(self) -> list[Detection]:
        return [h.detection for h in self.hits() if h.move]

    def summary(self) -> FilterSummary:
        hits = self.hits()
        moves = any(h.move for h in hits) or any(i.move for i in self.images)
        return FilterSummary(
            detections=len(hits) + sum(i.verdict.decision != "none" for i in self.images),
            confirmed=sum(h.move for h in hits) + sum(i.move for i in self.images),
            report_only=sum(h.detection.report_only for h in hits),
            images_review=sum(i.verdict.decision == "review" for i in self.images),
            redaction_map_ref=REDACTION_MAP_REF if moves else None)

    def with_choices(self, move_ids: Iterable[str]) -> FilterPlan:
        """The owner's review: exactly the ids in ``move_ids`` are moved to the vault."""
        ids = set(move_ids)
        known = {h.id for h in self.hits()} | {i.id for i in self.images}
        if ids - known:
            raise ValueError(f"unknown review ids: {sorted(ids - known)[:5]}")
        files = tuple(replace(f, hits=tuple(replace(h, move=h.id in ids) for h in f.hits))
                      for f in self.files)
        images = tuple(replace(i, move=i.id in ids) for i in self.images)
        return replace(self, files=files, images=images)

    # ------------------------------------------------------------- storage
    def to_json(self) -> str:
        def det(d: Detection) -> dict[str, Any]:
            return {"offset": d.offset, "length": d.length, "kind": d.kind,
                    "detector": d.detector, "score": d.score, "report_only": d.report_only}
        return json.dumps({
            "schema": PLAN_SCHEMA,
            "files": [{"rel": f.rel, "path": f.path, "sha256": f.sha256, "hits": [
                {"id": h.id, "move": h.move, "line": ln, **det(h.detection)}
                for h, ln in zip(f.hits, f.lines, strict=True)]} for f in self.files],
            "images": [{"id": i.id, "rel": i.rel, "path": i.path, "move": i.move,
                        "score": i.verdict.score, "decision": i.verdict.decision,
                        "reasons": list(i.verdict.reasons), "ocr": i.verdict.ocr_used}
                       for i in self.images],
            "skipped": list(self.skipped),
            "image_hashes": dict(self.image_hashes)}, ensure_ascii=False, indent=1)

    @classmethod
    def from_json(cls, raw: str) -> FilterPlan:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("schema") != PLAN_SCHEMA:
            raise ValueError("not a filter plan")
        files = []
        for f in data["files"]:
            hits = tuple(PlannedHit(h["id"], Detection(
                f["rel"], h["offset"], h["length"], h["kind"], h["detector"], h["score"],
                h["report_only"]), h["move"]) for h in f["hits"])
            files.append(PlannedFile(f["rel"], f["path"], f["sha256"], hits,
                                     tuple(h["line"] for h in f["hits"])))
        images = tuple(PlannedImage(i["id"], i["rel"], i["path"], ImageVerdict(
            i["rel"], i["score"], i["decision"], tuple(i["reasons"]), i["ocr"]), i["move"])
            for i in data["images"])
        return cls(tuple(files), images, tuple(data.get("skipped", ())),
                   tuple(sorted((data.get("image_hashes") or {}).items())))


def text_files(scan: ScanResult) -> list[tuple[str, Path]]:
    """``(rel, path)`` of every text file the filter reads, de-duplicated."""
    out: dict[str, Path] = {}
    for f in scan.text_inputs():
        if f.kind == "claude_skill":
            for rel, p in zip(f.payload["files"], f.payload["paths"], strict=True):
                out.setdefault(rel, Path(p))
        elif f.kind == "mcp_entry":
            out.setdefault(f.payload["config_rel"], f.source_path)
        else:
            out.setdefault(f.payload["rel"], f.source_path)
    return sorted(out.items())


def run_filter(scan: ScanResult, reader: HostReader | None = None, *,
               ocr_loader: Callable[[int], OcrEngine | None] = lambda _n: None,
               use_detect_secrets: bool = True) -> FilterPlan:
    rd = reader or HostReader(os=scan.os)
    files: list[PlannedFile] = []
    skipped: list[str] = []
    n = 0
    for rel, path in text_files(scan):
        try:
            text = rd.read_text(path)
        except (PermissionError, TooLarge, OSError):
            skipped.append(rel)
            continue
        hits, lines = [], []
        for d in detect(rel, text, use_detect_secrets=use_detect_secrets):
            n += 1
            hits.append(PlannedHit(f"d{n}", d, move=not d.report_only))
            lines.append(text.count("\n", 0, d.offset) + 1)
        files.append(PlannedFile(rel, str(path), sha256_text(text), tuple(hits),
                                 tuple(lines)))
    items: list[tuple[str, bytes | None]] = []
    paths: list[Path] = []
    unchecked: list[tuple[ImageVerdict, Path]] = []
    hashes: dict[str, str] = {}
    for f in scan.images():
        rel = f.payload["rel"]
        why = _not_readable(rd, f.source_path)
        if why is not None:  # never hydrate a cloud file or load a huge scan: owner looks
            unchecked.append((ImageVerdict(rel, REVIEW_AT, "review", (why,)), f.source_path))
            continue
        try:
            data: bytes | None = rd.read_bytes(f.source_path)
        except OSError:
            data = None
        if data is not None:
            hashes[rel] = sha256_bytes(data)
        items.append((rel, data))
        paths.append(f.source_path)
    verdicts = check_images(items, ocr_loader=ocr_loader)
    pairs = [*zip(verdicts, paths, strict=True), *unchecked]
    images = tuple(PlannedImage(f"i{k + 1}", v.rel, str(p), v, v.decision == "document")
                   for k, (v, p) in enumerate(pairs) if v.decision != "none")
    return FilterPlan(tuple(files), images, tuple(skipped), tuple(sorted(hashes.items())))


def _not_readable(rd: HostReader, path: Path) -> str | None:
    if rd.is_placeholder(path):
        return "only a cloud placeholder on this computer; not downloaded"
    try:
        if rd.size(path) > MAX_IMAGE_BYTES:
            return "too large to check here"
    except OSError:
        return None  # read_bytes reports it
    return None

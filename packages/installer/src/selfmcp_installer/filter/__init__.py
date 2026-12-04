"""Sensitive-data filter (ARCH §13.6, WS-Filter): text detectors, identity-document image
check with a lazy OCR extra, and the reviewed plan the redaction step consumes."""

from selfmcp_installer.filter.images import ImageVerdict, check_image, check_images
from selfmcp_installer.filter.ocr import OcrEngine, ensure_ocr, install_command
from selfmcp_installer.filter.phase import FilterPhase, review_form
from selfmcp_installer.filter.plan import (
    PLAN_FILE,
    FilterPlan,
    PlannedFile,
    PlannedHit,
    PlannedImage,
    run_filter,
    text_files,
)
from selfmcp_installer.filter.text import detect

__all__ = ["PLAN_FILE", "FilterPhase", "FilterPlan", "ImageVerdict", "OcrEngine", "PlannedFile",
           "PlannedHit", "PlannedImage", "check_image", "check_images", "detect",
           "ensure_ocr", "install_command", "review_form", "run_filter", "text_files"]

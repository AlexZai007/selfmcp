"""Lazy OCR extra (ARCH §13.6, O8): ``rapidocr`` + ``onnxruntime`` are fetched only when
the scan found candidate identity-document images, never by the default install or CI.

``ensure_ocr`` returns an engine or ``None`` (no candidates, owner declined, install
failed): the image check then decides from the heuristics alone, so "review" is the
fallback, never "not a document".
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

# Pinned like the ``ocr`` extra in packages/installer/pyproject.toml (ADR 0061, 0062):
# bounded above so a lazy install never takes an untested major release. ``pillow-heif``
# lets Pillow open iPhone HEIC photos for both the heuristics and OCR.
OCR_REQUIREMENTS = ("rapidocr>=3.4,<4", "onnxruntime>=1.22,<2", "pillow-heif>=1.1,<2")
INSTALL_TIMEOUT_S = 600


class OcrEngine(Protocol):
    def text(self, image: bytes) -> str:
        """All text found in the image, lines joined by newlines."""
        ...


class RapidOcr:
    """``rapidocr`` behind ``OcrEngine`` (imported only here, only when present)."""

    def __init__(self) -> None:
        from rapidocr import RapidOCR  # type: ignore[import-not-found]

        self._engine: Any = RapidOCR()

    def text(self, image: bytes) -> str:
        from PIL import Image

        with Image.open(io.BytesIO(image)) as im:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "PNG")
        result = self._engine(buf.getvalue())
        txts = getattr(result, "txts", None)
        if txts is None and isinstance(result, tuple) and result and result[0]:
            txts = [row[1] for row in result[0]]  # rapidocr 1.x shape
        return "\n".join(str(t) for t in (txts or ()))


_heif = {"ok": False, "tried": False}


def register_heif(*, retry: bool = False) -> bool:
    """Teach Pillow to open HEIC/HEIF when ``pillow-heif`` is installed (part of the OCR
    extra). Tried once per run; ``retry`` tries again after the extra was installed."""
    if _heif["ok"] or (_heif["tried"] and not retry):
        return _heif["ok"]
    _heif["tried"] = True
    try:
        from pillow_heif import register_heif_opener  # type: ignore[import-not-found]

        register_heif_opener()
        _heif["ok"] = True
    except Exception:  # absent or broken: HEIC images go to review
        _heif["ok"] = False
    return _heif["ok"]


def load_ocr() -> OcrEngine | None:
    register_heif(retry=True)
    try:
        return RapidOcr()
    except Exception:  # absent or broken extra: heuristics only
        return None


def find_uv() -> str | None:
    """``uv`` by absolute path (ARCH §13.1): the README installs it to ~/.local/bin."""
    exe = "uv.exe" if sys.platform == "win32" else "uv"
    cand = Path.home() / ".local" / "bin" / exe
    return str(cand) if cand.is_file() else shutil.which("uv")


def ocr_target(root: Path | None = None) -> Path:
    """Where the extra lives: ``~/.selfmcp/ocr/py<X.Y>``, one folder per Python version
    (its wheels are built for one). Never the ``uvx`` tool environment itself: changing
    that environment made ``uvx`` keep reusing it on later runs, so a rerun picked the
    old installer code (first real install, 2026-12-06)."""
    base = root if root is not None else Path.home() / ".selfmcp"
    return base / "ocr" / f"py{sys.version_info.major}.{sys.version_info.minor}"


def install_command(uv: str, python: str = sys.executable, *,
                    target: Path | None = None) -> list[str]:
    """Install the extra for the interpreter running the installer into ``target``
    (a folder added to ``sys.path`` at run time), leaving the ``uvx`` env untouched."""
    return [uv, "pip", "install", "--python", python, "--target",
            str(target or ocr_target()), *OCR_REQUIREMENTS]


def activate(target: Path) -> None:
    """Make the extra in ``target`` importable (appended: the installer's own packages
    always win over a copy the extra brought along)."""
    import importlib

    t = str(target)
    if target.is_dir() and t not in sys.path:
        sys.path.append(t)
        importlib.invalidate_caches()


Runner = Callable[[Sequence[str]], int]


def _run(cmd: Sequence[str]) -> int:
    return subprocess.run(list(cmd), check=False, timeout=INSTALL_TIMEOUT_S,  # noqa: S603 - fixed argv
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode


def ensure_ocr(candidates: int, *, run: Runner = _run, uv: str | None = None,
               loader: Callable[[], OcrEngine | None] = load_ocr,
               progress: Callable[[str], None] = lambda _l: None,
               target: Path | None = None) -> OcrEngine | None:
    """An OCR engine when ``candidates`` > 0, installing the extra on first need into
    ``target`` (``ocr_target()``), never into the installer's own environment."""
    if candidates <= 0:
        return None
    folder = target or ocr_target()
    activate(folder)
    engine = loader()
    if engine is not None:
        return engine
    uv = uv or find_uv()
    if uv is None:
        progress("OCR skipped: uv not found; images go to manual review")
        return None
    progress(f"Fetching the OCR add-on for {candidates} image(s) that may be documents")
    try:
        code = run(install_command(uv, target=folder))
    except (OSError, subprocess.SubprocessError):
        code = -1
    if code != 0:
        progress("OCR add-on could not be installed; images go to manual review")
        return None
    activate(folder)
    return loader()

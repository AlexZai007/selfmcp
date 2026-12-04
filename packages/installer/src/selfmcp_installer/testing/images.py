"""Generated test images for the identity-document check (ARCH §13.6, §17.2).

All documents say SPECIMEN, use ICAO's fictional state code ``UTO`` and random data, so
no real document is ever drawn or stored. Generated at materialize time; the repository
holds no image files for them.
"""

from __future__ import annotations

import random
import string
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageDraw

# ID-1 card (85.60 x 53.98 mm) and passport data page (125 x 88 mm), at about 6 px/mm.
ID1_SIZE = (514, 324)
PASSPORT_SIZE = (750, 528)


def _mrz_name(r: random.Random) -> str:
    return "SPECIMEN<<" + "".join(r.choice(string.ascii_uppercase) for _ in range(6))


def _mrz_line(text: str, width: int) -> str:
    return (text + "<" * width)[:width]


def _document(size: tuple[int, int], lines: list[str], mrz: list[str]) -> Image.Image:
    img = Image.new("RGB", size, (226, 232, 240))
    d = ImageDraw.Draw(img)
    w, h = size
    d.rectangle((12, 12, w - 12, h - 12), outline=(60, 80, 120), width=3)
    d.rectangle((28, 60, 28 + w // 4, 60 + h // 2), fill=(170, 180, 195))  # photo box
    y = 24
    for line in lines:
        d.text((w // 4 + 48, y + 36), line, fill=(20, 30, 50))
        y += 22
    d.text((w // 2 - 40, h // 2), "SPECIMEN", fill=(200, 30, 30))
    my = h - 20 - 18 * len(mrz)
    for line in mrz:
        d.text((24, my), line, fill=(0, 0, 0))
        my += 18
    return img


def passport_specimen(r: random.Random) -> Image.Image:
    name = _mrz_name(r)
    num = "".join(r.choice(string.digits) for _ in range(9))
    return _document(PASSPORT_SIZE, [
        "PASSPORT / PASSEPORT", "Type P   Code UTO", "Surname SPECIMEN",
        f"Passport No. {num}", "Date of expiry 01 JAN 2030"], [
        _mrz_line(f"P<UTO{name}", 44), _mrz_line(f"{num}0UTO9001014F3001012", 44)])


def id_card_specimen(r: random.Random) -> Image.Image:
    num = "".join(r.choice(string.ascii_uppercase + string.digits) for _ in range(9))
    return _document(ID1_SIZE, [
        "IDENTITY CARD", "UTO", "SPECIMEN"], [
        _mrz_line(f"I<UTO{num}", 30), _mrz_line("9001014F3001012UTO", 30),
        _mrz_line(_mrz_name(r), 30)])


def photo(r: random.Random) -> Image.Image:
    w, h = 640, 427
    img = Image.new("RGB", (w, h))
    px = img.load()
    assert px is not None
    shift = r.randrange(40)
    for y in range(h):
        for x in range(0, w, 4):
            c = (200 - y // 4 + shift, 120 + y // 6, 80 + x // 10)
            for dx in range(4):
                px[x + dx, y] = c
    return img


GENERATORS: dict[str, Callable[[random.Random], Image.Image]] = {
    "passport_specimen": passport_specimen,
    "id_card_specimen": id_card_specimen,
    "id_card_photo": id_card_specimen,  # the same card, saved with camera EXIF
    "photo": photo,
}
CAMERA = frozenset({"photo", "id_card_photo"})
# An iPhone HEIC file Pillow cannot open without pillow-heif: an ISO-BMFF ``ftyp heic``
# header and random bytes (no real photo is drawn or stored).
HEIC_STUB = "heic_stub"


def generate(kind: str, path: Path, *, seed: str) -> Path:
    r = random.Random(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == HEIC_STUB:
        box = b"ftyp" + b"heic" + b"\0\0\0\0" + b"mif1heic"
        path.write_bytes((len(box) + 4).to_bytes(4, "big") + box
                         + bytes(r.randrange(256) for _ in range(2048)))
        return path
    img = GENERATORS[kind](r)
    if path.suffix.lower() in (".jpg", ".jpeg"):
        exif = Image.Exif()
        if kind in CAMERA:
            exif[0x010F] = "ExampleCam"  # Make
            exif[0x0110] = "EC-1"  # Model
        img.save(path, "JPEG", quality=85, exif=exif)
    else:
        img.save(path, "PNG")
    return path

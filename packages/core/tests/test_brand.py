import base64
from pathlib import Path

from selfmcp_core import brand

ROOT = Path(__file__).resolve().parents[3]


def test_favicon_is_the_icon_svg() -> None:
    raw = base64.b64decode(brand.FAVICON_DATA_URI.split(",", 1)[1]).decode()
    assert raw == brand.ICON_SVG
    assert "<script" not in raw and "style=" not in raw


def test_panel_icon_matches_single_source() -> None:
    panel = ROOT / "packages/server/src/selfmcp_server/panel/static/icon.svg"
    assert panel.read_text() == brand.ICON_SVG


def test_brand_page_injects_header_favicon_and_css() -> None:
    doc = brand.brand_page("<html><head><title>x</title></head><body class=\"a\"><p>hi</p>"
                           "</body></html>")
    assert brand.FAVICON_LINK in doc and brand.BRAND_CSS in doc
    assert '<body class="a">' + brand.brand_html() + "<p>hi</p>" in doc
    assert "style=" not in brand.brand_html()

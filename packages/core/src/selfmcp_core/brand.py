"""SelfMCP brand mark: the single source every page and the MCP serverInfo use.

The drawing matches ``docs/assets/mark.svg`` and ``docs/assets/icon.svg``. Pages under a
strict CSP (``default-src 'none'``) embed :func:`brand_html` inline (presentation
attributes only, no ``style``) and :data:`FAVICON_LINK` (needs ``img-src data:``).
"""

from __future__ import annotations

import base64

ACCENT = "#2563eb"
ACCENT_ON_DARK = "#7aa2ff"
INK = "#1c1c1e"

# Shared drawing in a 64x64 frame (mark centre at ~31.5, 32).
_SHAPES = ('<path d="M44.94 32.69A15 15 0 1 1 31.31 19.06" fill="none" stroke="{ink}" '
           'stroke-width="6" stroke-linecap="round"/>'
           '<circle cx="30" cy="34" r="5.5" fill="{ink}"/>'
           '<path d="M30 34 45.5 18.5" stroke="{ink}" stroke-width="4.5" stroke-linecap="round"/>'
           '<circle cx="47" cy="17" r="5" fill="{dot}"/>')


def mark_svg(size: int = 28, *, ink: str = "currentColor", dot: str = ACCENT) -> str:
    """The bare mark; ``currentColor`` ink follows the page text colour (light/dark)."""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="6 6 52 52" width="{size}" '
            f'height="{size}" aria-hidden="true" focusable="false">'
            f'<g transform="translate(1.5 0)">{_SHAPES.format(ink=ink, dot=dot)}</g></svg>')


MARK_SVG = mark_svg(ink=INK)

ICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" '
            'aria-label="SelfMCP"><title>SelfMCP</title>'
            f'<rect width="64" height="64" rx="14" fill="{INK}"/>'
            '<g transform="translate(32 32) scale(.82) translate(-31.5 -32)">'
            f'{_SHAPES.format(ink="#ffffff", dot=ACCENT_ON_DARK)}</g></svg>\n')

FAVICON_DATA_URI = "data:image/svg+xml;base64," + base64.b64encode(ICON_SVG.encode()).decode()
FAVICON_LINK = f'<link rel="icon" type="image/svg+xml" href="{FAVICON_DATA_URI}">'


def brand_html(size: int = 28) -> str:
    """Mark + "SelfMCP" wordmark for the top of a page (style it via ``.brand``)."""
    return (f'<div class="brand">{mark_svg(size)}'
            '<span class="brand-name">SelfMCP</span></div>')


# CSS for pages whose stylesheet is inline; pages with a file stylesheet copy it there.
BRAND_CSS = (".brand{display:flex;align-items:center;gap:.5rem;font-weight:600;"
             "font-size:1.15rem;margin:0 0 1.25rem}.brand svg{flex:none}")


def brand_page(doc: str) -> str:
    """Add the favicon, the ``.brand`` CSS and the header to a whole HTML page string.

    Works on Jinja sources too (the inserted markup has no template syntax). The header
    goes right after the opening ``<body>`` tag; a page without ``<style>`` gets one.
    """
    css = BRAND_CSS + "</style>"
    doc = (doc.replace("</style>", css, 1) if "</style>" in doc
           else doc.replace("</head>", "<style>" + css + "</head>", 1))
    doc = doc.replace("</head>", FAVICON_LINK + "</head>", 1)
    start = doc.find("<body")
    end = doc.find(">", start) + 1 if start >= 0 else -1
    return doc[:end] + brand_html() + doc[end:] if end > 0 else doc

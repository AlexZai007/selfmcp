"""SelfMCP embedder process (ARCH §3.8, §22 D6; ADR 0050, ADR 0052).

``wire`` (shared schema), ``runtime`` (ONNX e5 behind the ``model`` extra, hash runtime for
tests), ``server`` (Starlette ``/embed`` + ``/status``). Off unless
``SELFMCP_EMBEDDER_ENABLED=1``; the default for a host comes from ``semantic_enabled``.
"""

from __future__ import annotations

__version__ = "0.1.0.dev0"


def main() -> None:  # pragma: no cover - process entry
    from selfmcp_embedder.server import serve

    serve()

"""Log scrubbing hook (ARCH §4.6, §4.11): runner and install output is scrubbed before it
leaves the orchestrator. Values are registered per instance: secret env values at start
(permanent), setup answers from the app (TTL) and secret outputs (permanent).

The app scrubs again with ``selfmcp_core.scrub`` before persisting; this is the first pass so
that ``GET /runners/<id>/logs`` never carries a registered value in any common encoding.
"""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Callable, Iterable
from typing import Protocol
from urllib.parse import quote, quote_plus

MASK = "[REDACTED]"
MIN_LEN = 4


class LogScrubber(Protocol):
    def register(self, instance: str, values: Iterable[str],
                 ttl_s: float | None = None) -> None: ...
    def scrub(self, instance: str, text: str) -> str: ...
    def forget(self, instance: str) -> None: ...


def encodings(value: str) -> set[str]:
    raw = value.encode()
    out = {value, quote(value, safe=""), quote_plus(value),
           base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode(),
           base64.b64encode(raw).decode().rstrip("="), binascii.hexlify(raw).decode()}
    return {v for v in out if len(v) >= MIN_LEN}


class ValueScrubber:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.values: dict[str, dict[str, float | None]] = {}

    def register(self, instance: str, values: Iterable[str], ttl_s: float | None = None) -> None:
        exp = None if ttl_s is None else self.clock() + ttl_s
        bucket = self.values.setdefault(instance, {})
        for v in values:
            if len(v) < MIN_LEN:
                continue
            for e in encodings(v):
                old = bucket.get(e, 0.0)
                bucket[e] = None if (exp is None or old is None) else max(exp, old)

    def _live(self, instance: str) -> list[str]:
        now = self.clock()
        bucket = self.values.get(instance, {})
        for k in [k for k, exp in bucket.items() if exp is not None and exp < now]:
            del bucket[k]
        return sorted(bucket, key=len, reverse=True)

    def scrub(self, instance: str, text: str) -> str:
        for v in self._live(instance):
            text = text.replace(v, MASK)
        return text

    def forget(self, instance: str) -> None:
        self.values.pop(instance, None)

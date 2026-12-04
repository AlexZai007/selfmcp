"""From the owner's reviewed ``FilterPlan`` to vault items, redacted texts and the
redaction map (ARCH §13.6).

Each moved value becomes one vault item with a generic title (``migration/<kind>-<n>``;
the same value in several files is one item). Its text is replaced by
``«vault:<title>»`` and every replacement is a ``Redaction(path, offset, original,
vault_ref)``; all of them form the ``RedactionMap`` stored as the vault item
``migration/redaction-map`` ("restore original text"). Values are taken from the files
again, after checking that **every** reviewed file still has the SHA-256 the owner
reviewed (not only the files with moved values).

The bundle is the uploader's gate: ``redacted(rel, text)`` raises for a file the filter
never read (skipped, found after the review) or whose text differs from the reviewed one,
and ``allowed(rel)`` / ``image_allowed(rel, data)`` tell what may go up at all.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from selfmcp_installer.contracts.redaction import (
    REDACTION_MAP_REF,
    Redaction,
    RedactionError,
    RedactionMap,
    SecretKind,
    apply,
    restore,
)
from selfmcp_installer.filter.plan import FilterPlan, sha256_bytes, sha256_text
from selfmcp_installer.scan.reader import HostReader

ItemKind = Literal["secret", "document"]


class FileChanged(RedactionError):
    """A reviewed file changed before the upload: rescan and review again."""


class NotReviewed(RedactionError):
    """The filter never read this file (skipped or new): it must not be uploaded."""


@dataclass(frozen=True)
class VaultItem:
    ref: str
    kind: ItemKind
    secret_kind: SecretKind
    value: str = field(default="", repr=False)  # secrets; empty for documents
    file: str | None = None  # documents: local image path, uploaded as the item's blob
    sources: tuple[str, ...] = ()  # rel paths that referred to it


@dataclass
class RedactionBundle:
    items: list[VaultItem] = field(default_factory=list)
    map: RedactionMap = field(default_factory=RedactionMap)
    texts: dict[str, str] = field(default_factory=dict, repr=False)  # rel -> redacted
    documents: list[str] = field(default_factory=list)  # rel paths moved as documents
    reviewed: dict[str, str] = field(default_factory=dict)  # text rel -> reviewed SHA-256
    images_kept: dict[str, str] = field(default_factory=dict)  # checked, not moved
    skipped: frozenset[str] = frozenset()

    @property
    def map_ref(self) -> str | None:
        return REDACTION_MAP_REF if self.map.redactions else None

    def allowed(self, rel: str) -> bool:
        """May this file go up at all (as redacted text or a plain attachment)?"""
        return rel in self.reviewed or rel in self.images_kept

    def redacted(self, rel: str, original: str) -> str:
        """The text to upload for ``rel``; ``original`` is the file as read now. Raises
        ``NotReviewed`` for a file the filter never read and ``FileChanged`` when the text
        is not the one the owner reviewed."""
        want = self.reviewed.get(rel)
        if want is None:
            why = "was skipped by the filter" if rel in self.skipped else "was not reviewed"
            raise NotReviewed(f"{rel} {why}; it is not uploaded")
        if sha256_text(original) != want:
            raise FileChanged(f"{rel} changed since the review; rescan and review again")
        return self.texts.get(rel, original)

    def image_allowed(self, rel: str, data: bytes) -> bool:
        """True for an image that was checked, not moved, and is unchanged since."""
        return self.images_kept.get(rel) == sha256_bytes(data)


def _kind_slug(kind: SecretKind) -> str:
    return kind.replace("_", "-")


def build(plan: FilterPlan, reader: HostReader | None = None) -> RedactionBundle:
    rd = reader or HostReader()
    refs: dict[str, str] = {}  # value -> ref
    counters: dict[str, int] = defaultdict(int)
    items: dict[str, VaultItem] = {}
    all_red: list[Redaction] = []
    out = RedactionBundle(skipped=frozenset(plan.skipped))
    for f in plan.files:
        try:
            text = rd.read_text(Path(f.path))
        except OSError as e:
            raise FileChanged(f"{f.rel} can no longer be read; rescan and review again") from e
        if sha256_text(text) != f.sha256:
            raise FileChanged(f"{f.rel} changed since the review; rescan and review again")
        out.reviewed[f.rel] = f.sha256
        moved = [h.detection for h in f.hits if h.move]
        if not moved:
            continue
        reds: list[Redaction] = []
        for d in sorted(moved, key=lambda d: d.offset):
            value = text[d.offset:d.end]
            ref = refs.get(value)
            if ref is None:
                slug = _kind_slug(d.kind)
                counters[slug] += 1
                ref = refs[value] = f"migration/{slug}-{counters[slug]}"
                items[ref] = VaultItem(ref, "secret", d.kind, value)
            it = items[ref]
            if f.rel not in it.sources:
                items[ref] = VaultItem(ref, it.kind, it.secret_kind, it.value, None,
                                       (*it.sources, f.rel))
            reds.append(Redaction(f.rel, d.offset, value, ref))
        out.texts[f.rel] = apply(text, reds)
        all_red += reds
    hashes = dict(plan.image_hashes)
    moved_images = {i.rel for i in plan.images if i.move}
    out.images_kept = {r: h for r, h in hashes.items() if r not in moved_images}
    n = 0
    for img in plan.images:
        if img.move:
            n += 1
            ref = f"migration/document-{n}"
            items[ref] = VaultItem(ref, "document", "identity_document", "", img.path,
                                   (img.rel,))
            out.documents.append(img.rel)
    out.items = list(items.values())
    out.map = RedactionMap(tuple(all_red))
    return out


def restore_text(rel: str, redacted: str, rmap: RedactionMap) -> str:
    """"Restore original text" for one file from the stored map."""
    return restore(redacted, rmap.for_path(rel))


def restore_all(texts: Mapping[str, str], rmap: RedactionMap) -> dict[str, str]:
    return {rel: restore_text(rel, t, rmap) for rel, t in texts.items()}

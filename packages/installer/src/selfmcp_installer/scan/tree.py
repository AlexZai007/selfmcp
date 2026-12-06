"""The file tree behind "Show details" on the scan screen: every file that would move,
by folder, with counts and sizes, so the owner can untick a folder or a file.

``build_tree(result, size)`` turns a ``ScanResult`` into ``Node``s (folders first, then
files, sorted by name); each node is one tree choice (``t<n>``). ``skips(nodes, picked)``
turns the ticked values back into the smallest list of logical paths to leave here
(``ScanOptions.skip``): an unticked folder covers everything in it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_installer.contracts.findings import FindingKind
from selfmcp_installer.contracts.ui import Choice
from selfmcp_installer.scan.scanner import ScanResult

FILE_KINDS: tuple[FindingKind, ...] = ("note_file", "image_file", "claude_md", "claude_agent",
                                      "claude_command",
                                      "claude_memory", "codex_agents_md")
MAX_LABEL = 120


@dataclass
class Node:
    rel: str
    label: str
    folder: bool
    parent: Node | None = None
    bytes: int = 0
    files: int = 0
    kids: dict[str, Node] = field(default_factory=dict)
    value: str = ""

    def choice(self) -> Choice:
        if self.folder:
            hint = f"{self.files} file{'s' if self.files != 1 else ''}, {_size(self.bytes)}"
        else:
            hint = _size(self.bytes)
        return Choice(value=self.value, label=self.label[:MAX_LABEL], hint=hint,
                      parent=self.parent.value if self.parent else None, weight=self.bytes)


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    v = float(n)
    for unit in ("KB", "MB", "GB"):
        v /= 1024
        if v < 1024 or unit == "GB":
            break
    return f"{v:.1f} {unit}" if v < 10 else f"{v:.0f} {unit}"


_size = human_size


def root_of(rel: str) -> tuple[str, str]:
    """``(root rel, label)``: the top folder a file is shown under."""
    parts = rel.split("/")
    if parts[0] == "vaults" and len(parts) > 2:
        return "/".join(parts[:2]), f"Obsidian vault {parts[1]}"
    if parts[:2] == ["home", ".claude"]:
        return "home/.claude", "Claude Code (~/.claude)"
    if parts[0] == "codex":
        return "codex", "Codex"
    if len(parts) > 2:
        return "/".join(parts[:2]), "/".join(parts[1:2])
    return parts[0], parts[0]


def files_of(result: ScanResult) -> list[tuple[str, Path]]:
    """``(rel, path)`` of every file that moves, de-duplicated."""
    out: dict[str, Path] = {}
    for f in result.of(*FILE_KINDS):
        if "rel" in f.payload:
            out.setdefault(str(f.payload["rel"]), f.source_path)
    for f in result.of("claude_skill"):
        for rel, p in zip(f.payload["files"], f.payload["paths"], strict=True):
            out.setdefault(str(rel), Path(p))
    return sorted(out.items())


def build_tree(result: ScanResult, size: Callable[[Path], int]) -> list[Node]:
    """Root nodes; every node has its ``value`` set in display order."""
    roots: dict[str, Node] = {}
    for rel, path in files_of(result):
        top, label = root_of(rel)
        node = roots.setdefault(top, Node(top, label, True))
        rest = rel[len(top) + 1:].split("/") if rel != top else [rel.rsplit("/", 1)[-1]]
        try:
            n = size(path)
        except OSError:
            n = 0
        for i, part in enumerate(rest):
            last = i == len(rest) - 1
            sub = f"{node.rel}/{part}"
            node = node.kids.setdefault(part, Node(sub, part, not last, node))
        node.bytes = n
        p = node.parent
        while p is not None:
            p.bytes += n
            p.files += 1
            p = p.parent
    ordered = sorted(roots.values(), key=lambda r: (not r.rel.startswith("vaults"), r.label))
    for k, node in enumerate(walk(ordered)):
        node.value = f"t{k}"
    return ordered


def children(n: Node) -> list[Node]:
    return sorted(n.kids.values(), key=lambda c: (not c.folder, c.label.lower()))


def walk(nodes: Iterable[Node]) -> Iterable[Node]:
    for n in nodes:
        yield n
        yield from walk(children(n))


def choices(nodes: list[Node]) -> tuple[Choice, ...]:
    return tuple(n.choice() for n in walk(nodes))


def skips(nodes: list[Node], picked: Collection[str]) -> tuple[str, ...]:
    """Logical paths to leave on this computer: each unticked node whose folders above
    are all ticked (an unticked folder already covers what is inside)."""
    out: list[str] = []

    def go(ns: Iterable[Node]) -> None:
        for n in ns:
            if n.value not in picked:
                out.append(n.rel)
                continue
            go(children(n))

    go(nodes)
    return tuple(out)


def counts(nodes: list[Node], skip: Collection[str]) -> tuple[int, int, int, int]:
    """(files moving, bytes moving, files left here, bytes left here)."""
    mv = mb = lv = lb = 0
    for n in walk(nodes):
        if n.folder:
            continue
        here = any(n.rel == s or n.rel.startswith(s + "/") for s in skip)
        if here:
            lv, lb = lv + 1, lb + n.bytes
        else:
            mv, mb = mv + 1, mb + n.bytes
    return mv, mb, lv, lb

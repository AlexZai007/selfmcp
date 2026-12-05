"""Report-only dry run (ADR 0094): scan + filter + migration inference on this computer,
rendered as a Markdown report of **counts, names and choices only**.

Nothing is uploaded, nothing on the computer changes, no installer state is created
(``~/.selfmcp`` is not touched), OCR is never installed (images get the non-OCR checks
only), and no secret value or note text reaches the report: per file it says how many
values would move to the vault, never which. ``check_no_values`` is the last gate: the
report is refused if any value the migration would send to the vault appears in it.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from selfmcp_core.connectors.infer import InferCatalog
from selfmcp_installer.contracts.findings import FindingKind
from selfmcp_installer.contracts.redaction import RedactionError
from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.filter.ocr import OcrEngine
from selfmcp_installer.filter.phase import ReviewGroups
from selfmcp_installer.filter.plan import KIND_LABEL, FilterPlan, run_filter
from selfmcp_installer.migrate.plan import MigrationItem, MigrationPlan, plan_migration
from selfmcp_installer.redaction.build import build
from selfmcp_installer.scan.options import ScanOptions
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import ScanResult, scan

HEADER = "# SelfMCP installer dry run (report only)"
CLIENT_NAMES = {"claude_code": "Claude Code", "claude_desktop": "Claude Desktop",
                "cursor": "Cursor", "codex": "Codex", "opencode": "OpenCode"}
CONTENT_KINDS: tuple[tuple[FindingKind, str], ...] = (
    ("claude_md", "CLAUDE.md files"), ("codex_agents_md", "Codex AGENTS.md files"),
    ("claude_skill", "Skills"), ("claude_agent", "Agents"), ("claude_command", "Commands"),
    ("claude_memory", "Memory files"), ("client_env", "Client env blocks"))


class ValueInReport(RuntimeError):
    """A value bound for the vault appears in the rendered report (never written)."""


def no_ocr(_n: int) -> OcrEngine | None:
    return None


@dataclass(frozen=True)
class DryRun:
    os: OsName
    scan: ScanResult
    filter: FilterPlan
    migration: MigrationPlan
    vault_by_file: Mapping[str, int]  # rel -> distinct values that would move (filter)
    vault_items: int | None  # distinct filter values overall; None if a file changed


def dry_run(os_name: OsName, env: Mapping[str, str], *, catalog: InferCatalog,
            reader: HostReader | None = None,
            ocr_loader: Callable[[int], OcrEngine | None] = no_ocr,
            options: ScanOptions | None = None) -> DryRun:
    """Everything phases 6-8 would decide, in memory, with the default choices (confirmed
    hits move, entropy-only hits stay; each MCP gets inference's suggested placement)."""
    rd = reader or HostReader(os=os_name)
    result = scan(os_name, env, reader=rd, options=options or ScanOptions())
    plan = run_filter(result, rd, ocr_loader=ocr_loader)
    migration = plan_migration(result.findings, catalog)
    by_file: dict[str, int] = {}
    total: int | None = None
    try:
        bundle = build(plan, rd)
        secrets = [i for i in bundle.items if i.kind == "secret"]
        total = len(secrets)
        for item in secrets:
            for rel in set(item.sources):
                by_file[rel] = by_file.get(rel, 0) + 1
    except RedactionError:  # a file changed between the two reads: count hits instead
        for f in plan.files:
            n = sum(h.move for h in f.hits)
            if n:
                by_file[f.rel] = n
    return DryRun(os_name, result, plan, migration, by_file, total)


# ------------------------------------------------------------------ rendering

def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _placement(it: MigrationItem) -> tuple[str, str]:
    """(proposed choice, reason) as the phase 8 form would show it."""
    if it.scope == "project":
        return "stays (project entry)", "project entries are never moved"
    if it.action in ("superseded",):
        return "replaced", it.reason or ""
    if it.action in ("unsupported", "rejected"):
        return "stays (not migrated)", it.reason or ""
    choice = "keep local" if it.default_placement == "device" else "move to server"
    reasons = (it.placement or {}).get("reasons") or []
    why = "; ".join(str(r) for r in reasons) or (it.reason or "")
    if not it.movable and it.default_placement == "device":
        why = f"cannot run on a server: {why}" if why else "cannot run on a server"
    return choice, why


def _vaults(dr: DryRun) -> list[str]:
    vaults = dr.scan.of("obsidian_vault")
    images = Counter(f.payload.get("vault") for f in dr.scan.of("image_file"))
    out = [f"## Obsidian vaults: {len(vaults)}", ""]
    if not vaults:
        return [*out, "None found.", ""]
    out += ["| Vault | Notes | Files | Images | Size | Sync |", "|---|---:|---:|---:|---:|---|"]
    for v in vaults:
        p = v.payload
        mb = (p.get("bytes") or 0) / 1_000_000
        out.append(f"| {_cell(p['name'])} | {p.get('notes', 0)} | {p.get('files', 0)} | "
                   f"{images.get(p['name'], 0)} | {mb:.1f} MB | "
                   f"{_cell(p.get('sync_root') or 'local')} |")
    return [*out, ""]


def _content(dr: DryRun) -> list[str]:
    out = ["## AI app content", "", "| Group | Count |", "|---|---:|"]
    for kind, label in CONTENT_KINDS:
        out.append(f"| {label} | {len(dr.scan.of(kind))} |")
    return [*out, ""]


def _mcps(dr: DryRun) -> list[str]:
    items = dr.migration.items
    out = [f"## MCP servers: {len(items)}", ""]
    if not items:
        return [*out, "None found.", ""]
    by_client: dict[str, list[MigrationItem]] = defaultdict(list)
    for it in items:
        by_client[it.client].append(it)
    for client, rows in by_client.items():
        out += [f"### {CLIENT_NAMES.get(client, client)}: {len(rows)}", "",
                "| MCP | Scope | Proposed | Can run on server | Secrets to vault | Reason |",
                "|---|---|---|---|---:|---|"]
        for it in rows:
            choice, why = _placement(it)
            scope = it.scope if it.project is None else "project"
            out.append(f"| {_cell(it.name)} | {scope} | {choice} | "
                       f"{'yes' if it.movable else 'no'} | {len(it.secrets)} | "
                       f"{_cell(why)[:300]} |")
        out.append("")
    keep = sum(_placement(i)[0] == "keep local" for i in items)
    move = sum(_placement(i)[0] == "move to server" for i in items)
    out += [f"Totals: {move} move to the server, {keep} keep local, "
            f"{len(dr.migration.drafts)} connector drafts, "
            f"{sum(len(d.secrets) for d in dr.migration.drafts)} MCP values to the vault "
            f"with their MCP (connect path), "
            f"first-party offers: {', '.join(dr.migration.offered) or 'none'}.", ""]
    projects = dr.scan.of("project_mcp_config")
    if projects:
        n = sum(len(f.payload["servers"]) for f in projects)
        out += [f"Project `.mcp.json` files (read for names only, never changed): "
                f"{len(projects)} with {n} servers.", ""]
    return out


def _secrets(dr: DryRun) -> list[str]:
    plan = dr.filter
    hits = plan.hits()
    moved = [h for h in hits if h.move]
    kinds = Counter(KIND_LABEL[h.detection.kind] for h in moved)
    total = dr.vault_items if dr.vault_items is not None else len(moved)
    out = ["## Secrets in notes and settings (counts only, no values)", "",
           f"- Detections: {len(hits)}; would move to the vault: {len(moved)} "
           f"({total} distinct values); kept for review (random-looking): "
           f"{sum(h.detection.report_only for h in hits)}",
           "- By kind: " + (", ".join(f"{k} {n}" for k, n in sorted(kinds.items()))
                            or "none"),
           f"- Images: {sum(i.verdict.decision == 'document' for i in plan.images)} look "
           f"like identity documents, "
           f"{sum(i.verdict.decision == 'review' for i in plan.images)} for review "
           f"(checked without OCR in this dry run)",
           f"- Files not read (too large or refused): {len(plan.skipped)}", ""]
    g = ReviewGroups.of(plan)
    out[-1:-1] = [f"- Review screen (ADR 0103): {len(g.sure)} file(s) with values that move "
                  f"by default, {g.random_files} file(s) with random-looking strings "
                  f"({len(g.random)} line(s) shown), {len(g.images)} image(s); one click "
                  "accepts every suggestion"]
    report_only = Counter(f.rel for f in plan.files for h in f.hits if h.detection.report_only)
    rows = sorted(set(dr.vault_by_file) | set(report_only))
    if rows:
        out += ["| File | To vault | Review only |", "|---|---:|---:|"]
        out += [f"| {_cell(r)} | {dr.vault_by_file.get(r, 0)} | {report_only.get(r, 0)} |"
                for r in rows]
        out.append("")
    return out


def _excluded(dr: DryRun) -> list[str]:
    ex = Counter(str(f.payload.get("reason")) for f in dr.scan.of("excluded"))
    out = ["## Not read", "",
           "- Hard excludes (never opened): "
           + (", ".join(f"{k} {n}" for k, n in sorted(ex.items())) or "none"),
           f"- Cloud placeholders (not downloaded; the install offers to download them "
           f"first): {len(dr.scan.of('cloud_placeholder'))}",
           f"- Permission denied: {len(dr.scan.of('permission_denied'))}"]
    out += [f"  - `{_cell(f.source_path)}`" for f in dr.scan.of("permission_denied")]
    out += [f"- Scan warnings: {len(dr.scan.warnings)}", ""]
    return out


def render(dr: DryRun, now: datetime | None = None) -> str:
    when = (now or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")
    counts = dr.scan.counts()
    lines = [HEADER, "",
             f"Generated {when} on {dr.os}. Nothing was uploaded, changed or moved to the "
             "Trash; no installer state was written. Defaults are the ones the installer "
             "would suggest; the owner can change each one during a real install.", "",
             "Finding counts: " + ", ".join(f"{k} {n}" for k, n in counts.items()), "",
             *_vaults(dr), *_content(dr), *_mcps(dr), *_secrets(dr), *_excluded(dr)]
    text = "\n".join(lines).rstrip() + "\n"
    check_no_values(text, dr)
    return text


def check_no_values(text: str, dr: DryRun) -> None:
    for s in dr.migration.vault_secrets():
        v = s.value.get_secret_value()
        if len(v) >= 6 and v in text:
            raise ValueInReport("a value bound for the vault appears in the report")


def write_report(path: Path, text: str) -> None:
    """Write the report; replace only an earlier dry-run report, never another file."""
    if path.exists():
        try:
            head = path.read_text(encoding="utf-8")[:len(HEADER)]
        except (OSError, UnicodeDecodeError):
            head = ""
        if head != HEADER:
            raise FileExistsError(f"{path} exists and is not a dry-run report")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")

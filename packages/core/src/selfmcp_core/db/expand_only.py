"""Expand-only check of Alembic revisions (ARCH §1.1 O25, §14.1; ADR 0074 #3).

An update rolls back by redeploying the previous images on the *migrated* database, so
every revision after the first release must leave the old code working: add tables,
columns (nullable or with a default), indexes that are not unique on existing data,
backfills. It must not drop, rename, narrow or delete.

The check reads the revision's source (``ast``, no import, stdlib only), so it runs in CI
(``tests/static``), in ``selfmcp db expand-check --from <head>`` inside a new app image
(what the updater calls before migrating) and in the release step.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

VERSIONS_DIR = Path(__file__).parent / "migrations" / "versions"
# Revisions written before the rule was enforced, all before the first release (three
# add a unique index, reviewed at the time: 0004, 0005, 0009). Never extend this list.
GRANDFATHERED: frozenset[str] = frozenset({
    "0001_m1_schema", "0002_procrastinate", "0003_m2a_identity_connectors",
    "0004_m2a_device_name_unique", "0005_m3_vault_approvals_panel",
    "0006_m3_auth_code_upstream_allow", "0007_m4_catalog_content", "0008_m4_catalog_holds",
    "0009_m5_tool_call_write_key"})

FORBIDDEN_OPS: frozenset[str] = frozenset({
    "drop_table", "drop_column", "drop_constraint", "drop_index", "rename_table",
    "drop_table_comment", "drop_column_comment", "batch_alter_table"})
_ALTER_OK_KWARGS = frozenset({"server_default", "comment", "existing_type",
                              "existing_nullable", "existing_server_default"})
_SQL_FORBIDDEN = re.compile(
    r"\b(DROP\s+(TABLE|COLUMN|INDEX|CONSTRAINT|TYPE|VIEW|FUNCTION|TRIGGER|SCHEMA)"
    r"|RENAME\b|TRUNCATE\b|DELETE\s+FROM"
    r"|ALTER\s+COLUMN\s+\S+\s+(SET\s+NOT\s+NULL|TYPE\b|SET\s+DATA\s+TYPE))",
    re.IGNORECASE)
REVIEWED_MARK = "# expand-only: reviewed"  # on a line of the reviewed call


@dataclass(frozen=True)
class Violation:
    revision: str
    line: int
    reason: str

    def __str__(self) -> str:
        return f"{self.revision}:{self.line}: {self.reason}"


def _str_value(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and node.args:  # sa.text("...")
        return _str_value(node.args[0])
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values
                       if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return None


def check_source(revision: str, source: str) -> list[Violation]:
    tree = ast.parse(source)
    lines = source.splitlines()
    out: list[Violation] = []
    upgrade = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "upgrade"), None)
    downgrade = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                      and n.name == "downgrade"), None)
    if upgrade is None:
        out.append(Violation(revision, 1, "no upgrade()"))
    if downgrade is None or not any(
            isinstance(s, ast.Raise) for s in ast.walk(downgrade)):
        out.append(Violation(revision, downgrade.lineno if downgrade else 1,
                             "downgrade() must raise (expand-only: no downgrade)"))
    for node in ast.walk(upgrade) if upgrade else ():
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        name = node.func.attr
        base = node.func.value
        if not (isinstance(base, ast.Name) and base.id == "op"):
            continue
        if name in FORBIDDEN_OPS:
            out.append(Violation(revision, node.lineno, f"op.{name} is not expand-only"))
        elif name == "alter_column":
            bad = [k.arg for k in node.keywords if k.arg not in _ALTER_OK_KWARGS
                   and not (k.arg == "nullable" and isinstance(k.value, ast.Constant)
                            and k.value.value is True)]
            if bad:
                out.append(Violation(revision, node.lineno,
                                     f"op.alter_column({bad[0]}=...) narrows or renames"))
        elif name == "create_index" and any(
                k.arg == "unique" and not (isinstance(k.value, ast.Constant)
                                           and k.value.value is False)
                for k in node.keywords) and not _reviewed(lines, node):
            out.append(Violation(revision, node.lineno, "a unique index on existing data "
                                 f"can fail; mark the line {REVIEWED_MARK!r} after review"))
        elif name == "execute":
            sql = _str_value(node.args[0]) if node.args else None
            if sql is None:
                if not _reviewed(lines, node):
                    out.append(Violation(revision, node.lineno, "dynamic op.execute: mark "
                                         f"the line {REVIEWED_MARK!r} after review"))
            elif m := _SQL_FORBIDDEN.search(sql):
                out.append(Violation(revision, node.lineno,
                                     f"SQL {m.group(0).split()[0].upper()} is not expand-only"))
    return out


def _reviewed(lines: list[str], node: ast.Call) -> bool:
    """The mark may sit on any line of the call (calls often span several lines)."""
    end = node.end_lineno or node.lineno
    return any(REVIEWED_MARK in lines[i - 1] for i in range(node.lineno, end + 1)
               if 0 < i <= len(lines))


def revisions(versions_dir: Path = VERSIONS_DIR) -> list[Path]:
    return sorted(p for p in versions_dir.glob("[0-9][0-9][0-9][0-9]_*.py"))


def check_after(from_head: str | None, versions_dir: Path = VERSIONS_DIR,
                grandfathered: Iterable[str] = GRANDFATHERED) -> list[Violation]:
    """Every revision newer than ``from_head`` (all when None), grandfathered ones skipped."""
    skip = set(grandfathered)
    out: list[Violation] = []
    for p in revisions(versions_dir):
        rev = p.stem
        if rev in skip or (from_head is not None and rev[:4] <= from_head[:4]):
            continue
        out.extend(check_source(rev, p.read_text(encoding="utf-8")))
    return out

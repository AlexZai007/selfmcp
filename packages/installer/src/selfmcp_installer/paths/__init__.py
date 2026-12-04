"""Path tables for macOS and Windows (ARCH §13.5). Skeleton by the M5 foundation
(ADR 0061); WS-Scan owns and extends it."""

from selfmcp_installer.paths.tables import (
    HARD_EXCLUDES,
    MACOS,
    SYNC_ROOTS,
    TABLES,
    WINDOWS,
    PathsError,
    PathSpec,
    Resolved,
    SyncRoot,
    bases,
    excluded_by,
    fixture_env,
    resolve,
    sync_root_of,
)

__all__ = ["HARD_EXCLUDES", "MACOS", "SYNC_ROOTS", "TABLES", "WINDOWS", "PathSpec",
           "PathsError", "Resolved", "SyncRoot", "bases", "excluded_by", "fixture_env",
           "resolve", "sync_root_of"]

"""Migration (ARCH §13.5, §4.14 (5)): client MCP entries -> connector drafts, device
capabilities and offers, through ``selfmcp_core.connectors.infer``."""

from selfmcp_installer.migrate.catalog import load_catalog
from selfmcp_installer.migrate.plan import (
    DraftPlan,
    MigrationItem,
    MigrationPlan,
    PlannedSecret,
    plan_migration,
)

__all__ = ["DraftPlan", "MigrationItem", "MigrationPlan", "PlannedSecret", "load_catalog",
           "plan_migration"]

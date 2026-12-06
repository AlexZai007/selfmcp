"""Panel routes, one file per screen. ``build(panel)`` attaches all of them."""

from __future__ import annotations

from selfmcp_server.panel.core import Panel
from selfmcp_server.panel.routes.activity import add as add_activity
from selfmcp_server.panel.routes.advanced import add as add_advanced
from selfmcp_server.panel.routes.backups import add as add_backups
from selfmcp_server.panel.routes.catalog_hold import add as add_catalog_hold
from selfmcp_server.panel.routes.connect import add as add_connect
from selfmcp_server.panel.routes.devices import add as add_devices
from selfmcp_server.panel.routes.home import add as add_home
from selfmcp_server.panel.routes.inbox import add as add_inbox
from selfmcp_server.panel.routes.mcp import add as add_mcp
from selfmcp_server.panel.routes.permissions import add as add_permissions
from selfmcp_server.panel.routes.security import add as add_security
from selfmcp_server.panel.routes.session import add as add_session
from selfmcp_server.panel.routes.setup import add as add_setup
from selfmcp_server.panel.routes.share import add as add_share
from selfmcp_server.panel.routes.skills import add as add_skills
from selfmcp_server.panel.routes.statistics import add as add_statistics
from selfmcp_server.panel.routes.telegram import add as add_telegram
from selfmcp_server.panel.routes.updates import add as add_updates
from selfmcp_server.panel.routes.vault import add as add_vault


def build(panel: Panel) -> None:
    # connect before mcp: ``/panel/mcp/add`` must win over ``/panel/mcp/{iid}``
    for add in (add_session, add_home, add_inbox, add_connect, add_mcp, add_setup,
                add_vault, add_permissions, add_activity, add_devices, add_advanced,
                add_catalog_hold, add_updates, add_backups, add_share, add_security, add_skills,
                add_telegram, add_statistics):
        add(panel)

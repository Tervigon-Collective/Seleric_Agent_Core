"""Vendored from pipeboard-co/meta-ads-mcp @ 63d0e5e (Business Source License 1.1,
see LICENSE and NOTICE in this directory). Importing this package registers the
vendored tool functions on ``server.mcp_server.tools``."""

from . import accounts, ads, ads_library, adsets, budget_schedules, campaigns, insights, targeting  # noqa: F401
from .server import mcp_server

TOOLS = mcp_server.tools

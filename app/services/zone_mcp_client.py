"""Fixed local stdio endpoint. Model data cannot choose a process or authority."""

import sys
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from app.core.config import get_settings
from app.services.read_dispatch import normalize_result, outcome

PROTOCOL_VERSION = "2026-07-28"


def server_parameters(permissions: frozenset[str]) -> StdioServerParameters:
    cfg = get_settings()
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.zone_mcp_server"],
        env={
            "DATABASE_URL": cfg.database_url,
            "ZONE_MCP_READ_ALLOWED": "1" if "read_zone" in permissions else "0",
        },
    )


async def call_zone(args: dict[str, Any], *, permissions: frozenset[str]) -> dict[str, Any]:
    if "read_zone" not in permissions:
        return outcome("denied", "tool_denied")
    try:
        async with Client(server_parameters(permissions), mode=PROTOCOL_VERSION) as client:
            result = await client.call_tool("check_zone", args)
            if result.is_error:
                return outcome("unavailable", "mcp_tool_error")
            return normalize_result("check_zone", result.structured_content)
    except Exception:
        # Includes grouped stdio/SDK failures; never fall back to SQL.
        return outcome("unavailable", "mcp_unavailable")

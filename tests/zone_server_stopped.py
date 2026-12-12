"""Deterministic fault: terminate the real server when the MCP tool request arrives."""

import asyncio
import os
import signal

from app import zone_mcp_server


async def stop(context, params):
    os.kill(os.getpid(), signal.SIGTERM)
    raise AssertionError("SIGTERM must terminate this process")


if __name__ == "__main__":
    zone_mcp_server.call_tool = stop
    asyncio.run(zone_mcp_server.main())

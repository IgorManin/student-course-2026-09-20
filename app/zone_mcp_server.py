"""One read-only stdio operation; stdout is reserved for MCP JSON-RPC."""

import asyncio
import os
from typing import Any

from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.services.read_dispatch import normalize_result, outcome
from app.services.t01_components import ZoneArgs, read_check


async def list_tools(
    context: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    return types.ListToolsResult(
        tools=[
            types.Tool(
                name="check_zone",
                description="Read the zone reference",
                input_schema=ZoneArgs.model_json_schema(),
            )
        ]
    )


async def call_tool(
    context: ServerRequestContext[Any], params: types.CallToolRequestParams
) -> types.CallToolResult:
    if params.name != "check_zone" or os.environ.get("ZONE_MCP_READ_ALLOWED") != "1":
        result = outcome("denied", "tool_denied")
    else:
        try:
            args = ZoneArgs.model_validate(params.arguments or {}).model_dump()
            if not args["district"].strip():
                raise ValueError("empty_district")
        except (ValidationError, ValueError):
            result = outcome("invalid_args", "tool_arguments_invalid")
        else:
            try:
                engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
                try:
                    async with async_sessionmaker(engine)() as session, session.begin():
                        await session.execute(text("SET TRANSACTION READ ONLY"))
                        result = normalize_result(
                            "check_zone", await read_check(session, "check_zone", args)
                        )
                finally:
                    await engine.dispose()
            except (SQLAlchemyError, ValueError):
                result = outcome("unavailable", "read_unavailable")
    return types.CallToolResult(content=[], structured_content=result)


async def main() -> None:
    server: Server[Any] = Server(
        "local-zone", version="1", on_list_tools=list_tools, on_call_tool=call_tool
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())

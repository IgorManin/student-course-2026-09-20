"""Run from the disposable compose project; no model or external server required."""

import argparse
import asyncio
import json
from importlib.metadata import version

import pytest
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.db.session import dispose_engine
from app.services import zone_mcp_client
from tests.integration.test_t01 import seed
from tests.integration.test_t16_mcp import dispatch


async def main(stopped: bool) -> None:
    if make_url(get_settings().database_url).database != "intake_test":
        raise RuntimeError("Demo requires a disposable intake_test database")
    try:
        await seed()
        direct = await dispatch()
        with pytest.MonkeyPatch.context() as patch:
            if stopped:
                original = zone_mcp_client.server_parameters

                def parameters(permissions):
                    params = original(permissions)
                    params.args = ["-m", "tests.zone_server_stopped"]
                    return params

                patch.setattr(zone_mcp_client, "server_parameters", parameters)
            remote = await dispatch(transport="mcp")
        assert remote["status"] == ("unavailable" if stopped else "ok")
        if not stopped:
            assert remote == direct
        print(
            json.dumps(
                {
                    "sdk": version("mcp"),
                    "protocol": zone_mcp_client.PROTOCOL_VERSION,
                    "server": "stopped_on_request" if stopped else "running",
                    "direct": direct,
                    "mcp": remote,
                    "equal": remote == direct,
                },
                ensure_ascii=False,
            )
        )
    finally:
        await dispose_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stopped", action="store_true", help="SIGTERM the real MCP process on request"
    )
    asyncio.run(main(parser.parse_args().stopped))

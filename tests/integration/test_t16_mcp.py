"""Actual SDK/stdin/stdout/subprocess roundtrips through the application dispatcher."""

import asyncio
import json
import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.services import zone_mcp_client
from app.services.read_dispatch import dispatch_read
from app.services.t01_components import ZoneArgs
from tests.integration.test_t01 import seed


async def dispatch(
    district="Приморский", *, transport="direct", permissions=frozenset({"read_zone"})
):
    async with get_sessionmaker()() as session:
        return await dispatch_read(
            session,
            "check_zone",
            {"district": district},
            facts={"district": district},
            permissions=permissions,
            zone_transport=transport,
        )


@pytest.mark.parametrize(
    "district,status,active",
    [
        ("Приморский", "ok", True),
        ("Колпино", "ok", False),
        ("Неизвестный", "not_found", None),
    ],
)
async def test_t16_real_stdio_matches_direct(_clean_db, district, status, active):
    await seed()
    direct, remote = await dispatch(district), await dispatch(district, transport="mcp")
    assert remote == direct
    assert remote["status"] == status
    assert remote["data"].get("active") is active
    print(
        "T16="
        + json.dumps({"district": district, "direct": direct, "mcp": remote}, ensure_ascii=False)
    )


async def test_t16_denied_before_reader_or_process(_clean_db, monkeypatch):
    from app.services import read_dispatch

    touched = []

    async def forbidden(*args, **kwargs):
        touched.append("data_or_process")
        raise AssertionError("Denied operation reached I/O")

    monkeypatch.setattr(zone_mcp_client, "call_zone", forbidden)
    async with get_sessionmaker()() as session:
        for transport in ("direct", "mcp"):
            result = await read_dispatch.dispatch_read(
                session,
                "check_zone",
                {"district": "Приморский"},
                facts={"district": "Приморский"},
                permissions=frozenset(),
                zone_transport=transport,
                reader=forbidden,
            )
            assert result["status"] == "denied"
    assert touched == []


async def test_t16_server_allowlist_schema_and_grant(_clean_db):
    await seed()
    params = zone_mcp_client.server_parameters(frozenset({"read_zone"}))
    async with Client(params, mode=zone_mcp_client.PROTOCOL_VERSION) as client:
        listed = await client.list_tools()
        assert [t.name for t in listed.tools] == ["check_zone"]
        assert listed.tools[0].input_schema == ZoneArgs.model_json_schema()
        for name, args, expected in [
            ("create_ticket", {}, "denied"),
            ("check_zone", {"district": "Приморский", "scope": "*"}, "invalid_args"),
            ("check_zone", {"district": 123}, "invalid_args"),
            ("check_zone", {"district": " "}, "invalid_args"),
        ]:
            result = await client.call_tool(name, args)
            assert result.structured_content["status"] == expected
    # No read authority: even an unreachable database is never consulted.
    denied = zone_mcp_client.server_parameters(frozenset())
    denied.env["DATABASE_URL"] = "postgresql+asyncpg://invalid:invalid@127.0.0.1:1/invalid"
    async with Client(denied, mode=zone_mcp_client.PROTOCOL_VERSION) as client:
        result = await client.call_tool("check_zone", {"district": "Приморский"})
        assert result.structured_content["status"] == "denied"


async def test_t16_stopped_server_no_sql_fallback(_clean_db, monkeypatch):
    await seed()
    # Separate process exits before answering any protocol request.
    monkeypatch.setattr(
        zone_mcp_client,
        "server_parameters",
        lambda _: StdioServerParameters(
            command=sys.executable, args=["-m", "tests.zone_server_stopped"]
        ),
    )
    result = await dispatch(transport="mcp")
    assert result["status"] == "unavailable" and result["data"] == {}
    assert (await dispatch())["data"]["active"] is True


async def test_t16_real_server_timeout_no_sql_fallback(_clean_db, monkeypatch):
    await seed()
    monkeypatch.setattr(get_settings(), "read_tool_timeout", 0.8)
    async with get_sessionmaker()() as blocker, blocker.begin():
        # The real MCP process reaches SQL and blocks. Local dispatcher has no direct fallback.
        await blocker.execute(text("LOCK TABLE service_zones IN ACCESS EXCLUSIVE MODE"))
        result = await asyncio.wait_for(dispatch(transport="mcp"), timeout=5)
    assert result["status"] == "unavailable" and result["data"] == {}
    assert (await dispatch())["status"] == "ok"


async def test_t16_real_graph_uses_mcp(_clean_db, monkeypatch):
    from app.run_t01 import submit
    from tests.integration.test_t01 import TEXT, Model

    await seed()
    monkeypatch.setattr(get_settings(), "zone_transport", "mcp")
    result = await submit(TEXT, "t16-graph", client=Model(), t01_policy=True)
    assert result["status"] == "done" and len(result["action_ids"]) == 2


@pytest.mark.parametrize("transport", ["direct", "mcp"])
@pytest.mark.parametrize("fault", ["boolean", "size"])
async def test_common_result_validator_before_model(_clean_db, monkeypatch, transport, fault):
    async def invalid(*args, **kwargs):
        return {
            "status": "ok",
            "reason": None,
            "source_refs": [],
            "data": {
                "district": "Приморский",
                "active": "true" if fault == "boolean" else True,
                "source_version": "я" * 40000 if fault == "size" else "z1",
            },
        }

    monkeypatch.setattr(zone_mcp_client, "call_zone", invalid)
    async with get_sessionmaker()() as session:
        result = await dispatch_read(
            session,
            "check_zone",
            {"district": "Приморский"},
            facts={"district": "Приморский"},
            permissions=frozenset({"read_zone"}),
            zone_transport=transport,
            reader=invalid,
        )
    assert result["status"] == "unavailable" and result["reason"] == "invalid_tool_result"

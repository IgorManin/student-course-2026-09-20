"""0008 preserves all previous rows and backfills each event's input identity."""

import asyncio

import pytest
from alembic import command
from sqlalchemy import text

from app.db.session import dispose_engine, get_sessionmaker
from app.run_t01 import submit
from tests.conftest import _alembic_config
from tests.integration.test_escalation_migration import snapshot
from tests.integration.test_t01 import TEXT, Model, seed


def test_0008_preserves_existing_t01(_schema):
    cfg = _alembic_config()

    async def initial():
        await seed()
        try:
            return await submit(TEXT, "migration-t05", client=Model(), t01_policy=True)
        finally:
            await dispose_engine()

    result = asyncio.run(initial())
    command.downgrade(cfg, "0007")
    before = asyncio.run(snapshot())
    try:
        command.upgrade(cfg, "head")
        after = asyncio.run(snapshot())
        for table, rows in before.items():
            for previous, current in zip(rows, after[table], strict=True):
                assert {key: current[key] for key in previous} == previous

        async def identities():
            async with get_sessionmaker()() as reader:
                row = (
                    await reader.execute(
                        text(
                            "SELECT e.message_id,m.id,e.idem_key,r.idem_key,r.round_count "
                            "FROM workflow_events e JOIN messages m ON m.request_id=e.request_id "
                            "AND m.direction='in' JOIN requests r ON r.id=e.request_id"
                        )
                    )
                ).one()
                assert row[0] == row[1] and row[2] == row[3] and row[4] == 0
            assert await submit(TEXT, "migration-t05", client=Model(), t01_policy=True) == result
            await dispose_engine()

        asyncio.run(identities())
    finally:
        command.upgrade(cfg, "head")

        async def clean():
            async with get_sessionmaker()() as session, session.begin():
                await session.execute(
                    text(
                        "TRUNCATE escalations, actions, tickets, messages, workflow_events, "
                        "llm_calls, requests, price, service_zones"
                    )
                )
                for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                    await session.execute(text(f"TRUNCATE {table}"))
                await session.execute(text("ALTER SEQUENCE request_seq RESTART WITH 1"))
            await dispose_engine()

        asyncio.run(clean())


@pytest.mark.parametrize("legacy_status", ["new", "rejected"])
def test_0008_backfills_pre_workflow_request(_schema, legacy_status):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    cfg = _alembic_config()
    command.downgrade(cfg, "0005")

    async def insert_legacy():
        async with get_sessionmaker()() as writer, writer.begin():
            await writer.execute(
                text(
                    "INSERT INTO requests(id,channel,thread_key,idem_key,status,raw_text) "
                    "VALUES ('REQ-LEGACY','form','form:anon','form:legacy',"
                    ":status,'Legacy request')"
                ),
                {"status": legacy_status},
            )
        await dispose_engine()

    asyncio.run(insert_legacy())
    try:
        command.upgrade(cfg, "head")

        async def duplicate():
            async with AsyncClient(
                transport=ASGITransport(app=create_app()), base_url="http://test"
            ) as http:
                response = await http.post(
                    "/requests",
                    headers={"X-API-Key": "test-key"},
                    json={"channel": "form", "message_id": "legacy", "raw_text": "Legacy request"},
                )
                assert response.status_code == 200
                assert response.json()["id"] == "REQ-LEGACY"
                assert response.json()["event_id"]
                assert response.json()["status"] == legacy_status
            if legacy_status == "rejected":
                model = Model()
                replay = await submit("Legacy request", "legacy", client=model)
                assert replay["status"] == "rejected" and model.calls == []
            async with get_sessionmaker()() as reader:
                assert await reader.scalar(text("SELECT count(*) FROM requests")) == 1
                assert await reader.scalar(text("SELECT count(*) FROM workflow_events")) == 1
                assert await reader.scalar(text("SELECT text FROM messages")) == "Legacy request"
            await dispose_engine()

        asyncio.run(duplicate())
    finally:
        command.upgrade(cfg, "head")

        async def clean():
            async with get_sessionmaker()() as writer, writer.begin():
                await writer.execute(text("TRUNCATE requests, messages, workflow_events CASCADE"))
            await dispose_engine()

        asyncio.run(clean())

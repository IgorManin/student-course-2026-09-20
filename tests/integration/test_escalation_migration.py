"""0007 must preserve the already committed T01 and permit future runs per request."""

import asyncio
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db.session import dispose_engine, get_sessionmaker
from app.run_t01 import submit
from tests.conftest import _alembic_config
from tests.integration.test_t01 import TEXT, Model, seed


async def snapshot():
    try:
        async with get_sessionmaker()() as session:
            return {
                table: (
                    await session.execute(
                        text(
                            # Table names come only from the fixed tuple below.
                            f"SELECT to_jsonb(t) FROM {table} t "  # noqa: S608
                            "ORDER BY to_jsonb(t)::text"
                        )
                    )
                )
                .scalars()
                .all()
                for table in (
                    "requests",
                    "workflow_events",
                    "messages",
                    "tickets",
                    "actions",
                    "llm_calls",
                    "price",
                    "service_zones",
                )
            }
    finally:
        await dispose_engine()


def test_0007_roundtrip_preserves_t01(_schema):
    cfg = _alembic_config()
    command.downgrade(cfg, "0006")

    async def initial():
        try:
            await seed()
            return await submit(TEXT, "migration-t01", client=Model(), t01_policy=True)
        finally:
            await dispose_engine()

    result = asyncio.run(initial())
    before = asyncio.run(snapshot())
    assert result["status"] == "done"
    try:
        command.upgrade(cfg, "head")
        assert asyncio.run(snapshot()) == before

        async def constraints():
            args = {
                "id": uuid4(),
                "request": result["request_id"],
                "event": result["event_id"],
                "run": result["run_id"],
            }
            statement = text(
                "INSERT INTO escalations(id,request_id,event_id,run_id,"
                "reason,state_schema_version,state_snapshot) "
                "VALUES (:id,:request,:event,:run,'test',2,'{}'::jsonb)"
            )
            async with get_sessionmaker()() as session, session.begin():
                await session.execute(statement, args)
            with pytest.raises(IntegrityError):
                async with get_sessionmaker()() as session, session.begin():
                    await session.execute(statement, {**args, "id": uuid4()})
            async with get_sessionmaker()() as session, session.begin():
                await session.execute(statement, {**args, "id": uuid4(), "run": uuid4()})
                assert await session.scalar(text("SELECT count(*) FROM escalations")) == 2
            await dispose_engine()

        asyncio.run(constraints())
        command.downgrade(cfg, "0006")
        assert asyncio.run(snapshot()) == before
        command.upgrade(cfg, "head")
        assert asyncio.run(snapshot()) == before
        print("0006 → 0007 → 0006 → 0007: T01 rows unchanged; unique run, non-unique request")
    finally:
        command.upgrade(cfg, "head")

        async def clean():
            async with get_sessionmaker()() as session, session.begin():
                await session.execute(
                    text(
                        "TRUNCATE escalations, actions, tickets, messages, workflow_events, "
                        "llm_calls, "
                        "requests, price, service_zones"
                    )
                )
                for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                    await session.execute(text(f"TRUNCATE {table}"))
                await session.execute(text("ALTER SEQUENCE request_seq RESTART WITH 1"))
            await dispose_engine()

        asyncio.run(clean())

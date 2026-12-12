"""M5.1: реальные миграции, upsert и атомарность на intake_test."""

from __future__ import annotations

import asyncio
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models import Client, KBChunk, KBDocument, Price, ServiceZone
from app.services.reference_import import import_batches, prepare_batch
from tests.conftest import _alembic_config

REFERENCE = Path("data/course_pack/reference")


async def counts(session: AsyncSession) -> list[int]:
    return [
        int((await session.scalar(select(func.count()).select_from(model))) or 0)
        for model in (Client, Price, ServiceZone, KBDocument, KBChunk)
    ]


async def test_repeat_and_update_between_batches(session: AsyncSession, tmp_path: Path) -> None:
    originals = await asyncio.to_thread(
        lambda: {p: p.read_bytes() for p in REFERENCE.glob("*.json")}
    )
    batches = [
        prepare_batch("clients", REFERENCE / "clients.json"),
        prepare_batch("price", REFERENCE / "price.json"),
        prepare_batch("zones", REFERENCE / "zones.json"),
    ]
    assert await counts(session) == [0, 0, 0, 0, 0]
    reports = await import_batches(session, batches)
    await session.commit()
    assert [r["loaded"] for r in reports] == [2, 29, 18]
    assert await counts(session) == [2, 29, 18, 0, 0]
    await import_batches(session, batches)
    await session.commit()
    assert await counts(session) == [2, 29, 18, 0, 0]
    price = await session.get(Price, "SRV-1007")
    assert price is not None
    assert (price.name, price.category, price.price, price.unit, price.active) == (
        "Замена смесителя",
        "Сантехника",
        Decimal("2500.00"),
        "услуга",
        True,
    )
    assert price.source_row == 1 and price.source_hash == batches[1].source_hash
    changed = json.loads(originals[REFERENCE / "price.json"])
    changed[0]["price"] = 2700
    source = tmp_path / "updated-price.json"
    source.write_text(json.dumps(changed))
    await import_batches(session, [prepare_batch("price", source)])
    await session.commit()
    await session.refresh(price)
    assert price.price == Decimal("2700.00")
    assert await counts(session) == [2, 29, 18, 0, 0]
    assert all(p.read_bytes() == content for p, content in originals.items())


@pytest.mark.parametrize("reverse", [False, True])
async def test_conflict_rejects_all_versions_and_preserves_old_price(
    session: AsyncSession, tmp_path: Path, reverse: bool
) -> None:
    await import_batches(session, [prepare_batch("price", REFERENCE / "price.json")])
    await session.commit()
    original = json.loads((REFERENCE / "price.json").read_text())[0]
    rows = [
        {**original, "price": 3000},
        {**original, "price": 4000},
        {**original, "code": "NEW", "price": 3000},
        {**original, "code": "NEW", "price": 4000},
    ]
    if reverse:
        rows.reverse()
    source = tmp_path / "conflicts.json"
    source.write_text(json.dumps(rows))
    batch = prepare_batch("price", source)
    assert batch.report()["conflicting"] == 4
    assert batch.report()["loaded"] == 0
    assert {issue.row for issue in batch.issues} == {1, 2, 3, 4}
    await import_batches(session, [batch])
    await session.commit()
    assert await session.scalar(select(Price.price).where(Price.code == "SRV-1007")) == 2500
    assert await session.get(Price, "NEW") is None


async def test_dirty_rows_and_shared_phone(session: AsyncSession, tmp_path: Path) -> None:
    fixture = Path("data/course_pack/fixtures/dirty_imports.json")
    dirty = json.loads(await asyncio.to_thread(fixture.read_text))
    price_file = tmp_path / "price.json"
    price_file.write_text(json.dumps([item["row"] for item in dirty]))
    clients = json.loads((REFERENCE / "clients.json").read_text())
    clients[1]["phone"] = clients[0]["phone"]
    client_file = tmp_path / "clients.json"
    client_file.write_text(json.dumps(clients))
    reports = await import_batches(
        session, [prepare_batch("price", price_file), prepare_batch("clients", client_file)]
    )
    await session.commit()
    assert reports[0]["skipped"] == 3
    assert await counts(session) == [2, 1, 0, 0, 0]
    inactive = await session.get(Price, "D-4")
    assert inactive is not None and not inactive.active and inactive.price == 900
    assert inactive.name is None and inactive.unit is None
    assert set(
        (
            await session.scalars(
                select(Client.client_id).where(Client.phone == clients[0]["phone"])
            )
        ).all()
    ) == {7, 9}


async def test_district_key_updates_normalized_row(session: AsyncSession, tmp_path: Path) -> None:
    source = tmp_path / "zones.json"
    source.write_text(json.dumps([{"district": "  Приморский  ", "active": True}]))
    await import_batches(session, [prepare_batch("zones", source)])
    await session.commit()
    source.write_text(json.dumps([{"district": "ПРИМОРСКИЙ", "active": False}]))
    await import_batches(session, [prepare_batch("zones", source)])
    await session.commit()
    assert await counts(session) == [0, 0, 1, 0, 0]
    zone = await session.get(ServiceZone, "приморский")
    assert zone is not None and zone.active is False


async def test_failed_transaction_leaves_no_partial_import(session: AsyncSession) -> None:
    with pytest.raises(RuntimeError, match="injected_failure"):
        async with session.begin():
            await import_batches(session, [prepare_batch("clients", REFERENCE / "clients.json")])
            raise RuntimeError("injected_failure")
    assert await counts(session) == [0, 0, 0, 0, 0]


async def test_cli_mixed_batch_rejects_nul_and_commits_valid_row(
    session: AsyncSession, tmp_path: Path
) -> None:
    source = tmp_path / "price.json"
    source.write_text(
        json.dumps(
            [
                {
                    "code": "A-GOOD",
                    "name": "Работа",
                    "price": 100,
                    "unit": "услуга",
                    "active": True,
                },
                {
                    "code": "Z-BAD",
                    "name": "bad\u0000name",
                    "price": 900,
                    "unit": "услуга",
                    "active": True,
                },
            ]
        )
    )
    (tmp_path / "clients.json").write_text("[]")
    (tmp_path / "zones.json").write_text("[]")
    original = source.read_bytes()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.seed",
        "--reference-dir",
        str(tmp_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 2, (stdout.decode(), stderr.decode())
    report = json.loads(stdout)
    assert report["committed"] is True and report["incomplete"] is True
    price_report = report["reports"][1]
    assert (price_report["loaded"], price_report["skipped"]) == (1, 1)
    assert price_report["issues"] == [
        {
            "source": str(source),
            "row": 2,
            "key": "Z-BAD",
            "reason": "nul_in_name",
            "admitted": False,
            "validation_reason": None,
        }
    ]
    good = await session.get(Price, "A-GOOD")
    assert good is not None and good.name == "Работа" and good.price == Decimal("100.00")
    assert await session.get(Price, "Z-BAD") is None
    assert await counts(session) == [0, 1, 0, 0, 0]
    assert source.read_bytes() == original


async def test_database_error_rolls_back_import(session: AsyncSession) -> None:
    with pytest.raises(DBAPIError):
        async with session.begin():
            await import_batches(session, [prepare_batch("clients", REFERENCE / "clients.json")])
            await session.execute(text("SELECT 1 / 0"))
    assert await counts(session) == [0, 0, 0, 0, 0]


def test_upgrade_and_downgrade_preserve_existing_request(_schema: None) -> None:
    async def sql(statement: str) -> list[object]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement))
                return list(result.scalars()) if result.returns_rows else []
        finally:
            await engine.dispose()

    cfg = _alembic_config()
    command.downgrade(cfg, "0001")
    try:
        asyncio.run(
            sql("""INSERT INTO requests
            (id,channel,thread_key,idem_key,status,raw_text,client_id)
            VALUES ('LEGACY-M5','form','form:legacy','form:legacy','new','старое обращение',999)
        """)
        )
        before = asyncio.run(sql("SELECT to_jsonb(r) FROM requests r WHERE id='LEGACY-M5'"))
        command.upgrade(cfg, "head")
        after = asyncio.run(
            sql("""SELECT to_jsonb(r) - ARRAY[
            'validation_outcome','validation_reason','validation_sources','cost_total',
            'route_decision','route_reason','round_count','last_question_at']
            FROM requests r WHERE id='LEGACY-M5'""")
        )
        assert before == after
        assert asyncio.run(sql("SELECT cost_total FROM requests WHERE id='LEGACY-M5'")) == [0]
        assert asyncio.run(
            sql("""SELECT validation_outcome IS NULL AND
            validation_reason IS NULL AND validation_sources IS NULL
            AND route_decision IS NULL AND route_reason IS NULL
            AND round_count=0 AND last_question_at IS NULL
            FROM requests WHERE id='LEGACY-M5'""")
        ) == [True]
        command.downgrade(cfg, "0001")
        assert asyncio.run(sql("SELECT to_jsonb(r) FROM requests r WHERE id='LEGACY-M5'")) == before
    finally:
        command.upgrade(cfg, "head")
        asyncio.run(sql("DELETE FROM workflow_events WHERE request_id='LEGACY-M5'"))
        asyncio.run(sql("DELETE FROM messages WHERE request_id='LEGACY-M5'"))
        asyncio.run(sql("DELETE FROM requests WHERE id='LEGACY-M5'"))

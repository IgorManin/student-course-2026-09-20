"""M6 first-event branches through the real API, graph and PostgreSQL saver."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select, text

from app.core.llm.base import LLMResult
from app.db.session import get_sessionmaker
from app.models import Action, Event, LLMCall, Message, Request, Ticket
from app.run_t01 import submit
from app.services import answering, retrieval, t01_workflow

# M6 specifies advertising without an address; retain an actual course-pack example.
SPAM = next(
    json.loads(line)["input"]["text"]
    for line in Path("data/course_pack/scenarios.jsonl").read_text().splitlines()
    if json.loads(line).get("case_id") == "CLF-4-01"
)


class Classifier:
    def __init__(self, kind, priority="средний"):
        self.kind, self.priority = kind, priority
        self.calls = 0

    async def complete(self, messages, *, schema=None, tools=None, **kwargs):
        self.calls += 1
        assert schema.__name__ == "Classification" and tools is None
        return LLMResult(
            structured={"req_type": self.kind, "priority": self.priority},
            model="controlled-routes",
            latency_ms=0,
        )


@pytest.mark.parametrize(
    "content,kind,status,decision,outcome,reason",
    [
        (SPAM, "спам", "rejected", "reject", "спам", "спам"),
        ("Мастер не пришёл", "жалоба", "escalated", "эскалация", "ок:не_заявка", "жалоба"),
    ],
)
async def test_first_event_branch(
    _clean_db, monkeypatch, content, kind, status, decision, outcome, reason
):
    grounded = Mock(side_effect=AssertionError("extraction must not run"))
    sql_check = AsyncMock(side_effect=AssertionError("SQL checks must not run"))
    rag = AsyncMock(side_effect=AssertionError("RAG must not run"))
    monkeypatch.setattr(t01_workflow, "grounded", grounded)
    monkeypatch.setattr(t01_workflow, "read_check", sql_check)
    monkeypatch.setattr(retrieval, "retrieve", rag)
    monkeypatch.setattr(answering, "answer", rag)
    model = Classifier(kind)
    result = await submit(content, "first-branch", client=model)
    assert result["status"] == status
    assert (result["route_decision"], result["validation_outcome"], result["route_reason"]) == (
        decision,
        outcome,
        reason,
    )
    assert result["steps"] == ["context", "classify", "route", "finish"]
    grounded.assert_not_called()
    sql_check.assert_not_called()
    rag.assert_not_called()
    async with get_sessionmaker()() as session:
        req = await session.get(Request, result["request_id"])
        assert (req.status, req.route_decision, req.validation_outcome, req.route_reason) == (
            status,
            decision,
            outcome,
            reason,
        )
        for table in (Ticket, Action):
            assert await session.scalar(select(func.count()).select_from(table)) == 0
        assert (
            await session.scalar(
                select(func.count()).select_from(Message).where(Message.direction == "out")
            )
            == 0
        )
        assert await session.scalar(text("SELECT count(*) FROM escalations")) == int(
            kind == "жалоба"
        )
        assert (await session.scalars(select(Event))).one().result == result
    assert await submit(content, "first-branch", client=model) == result
    assert model.calls == 1


async def effect_counts(request_id):
    async with get_sessionmaker()() as session:
        result = {}
        for name, table in [("tickets", Ticket), ("actions", Action)]:
            result[name] = await session.scalar(
                select(func.count()).select_from(table).where(table.request_id == request_id)
            )
        for name, kind in [("confirms", "confirm"), ("outgoing", None)]:
            query = (
                select(func.count())
                .select_from(Message)
                .where(Message.request_id == request_id, Message.direction == "out")
            )
            if kind:
                query = query.where(Message.kind == kind)
            result[name] = await session.scalar(query)
        result["escalations"] = await session.scalar(
            text("SELECT count(*) FROM escalations WHERE request_id=:rid"), {"rid": request_id}
        )
        return result


@pytest.mark.parametrize(
    "content,kind,priority,reason",
    [
        ("Заработок без опыта: внесите стартовый платёж и получите доход.", "спам", None, "спам"),
        (SPAM, "спам", "срочный", "спам"),
        ("Мастер не пришёл", "жалоба", None, "жалоба"),
        ("Работа выполнена плохо, хочу пожаловаться.", "жалоба", "срочный", "жалоба"),
        ("Непонятное сообщение", None, "средний", "тип_не_подтверждён"),
        ("Замените смеситель", "заявка", None, "тип_не_подтверждён"),
        ("Какой срок гарантии?", "вопрос", "средний", "ответ_не_подтверждён"),
    ],
)
async def test_classification_variants(_clean_db, monkeypatch, content, kind, priority, reason):
    from tests.integration.test_indexing import FakeEmbedder

    monkeypatch.setattr(retrieval, "get_embedder", FakeEmbedder)
    model = Classifier(kind, priority)
    result = await submit(content, "variant", client=model)
    assert result["route_reason"] == reason and model.calls == 1
    assert result["steps"] == (
        ["context", "classify", "retrieve", "answer", "route", "finish"]
        if kind == "вопрос"
        else ["context", "classify", "route", "finish"]
    )
    assert await effect_counts(result["request_id"]) == {
        "tickets": 0,
        "actions": 0,
        "confirms": 0,
        "outgoing": 0,
        "escalations": int(kind != "спам"),
    }
    print(
        {
            "scenario": kind,
            "status": result["status"],
            "route": result["route_decision"],
            "validation": result["validation_outcome"],
            "reason": reason,
            "steps": result["steps"],
            "counts": await effect_counts(result["request_id"]),
        }
    )


@pytest.mark.parametrize("kind,content", [("спам", SPAM), ("жалоба", "Мастер не пришёл")])
async def test_concurrent_same_message(_clean_db, kind, content):
    model = Classifier(kind)
    results = await asyncio.gather(*(submit(content, "concurrent", client=model) for _ in range(3)))
    assert results[0] == results[1] == results[2] and model.calls == 1
    assert await effect_counts(results[0]["request_id"]) == {
        "tickets": 0,
        "actions": 0,
        "confirms": 0,
        "outgoing": 0,
        "escalations": int(kind == "жалоба"),
    }
    async with get_sessionmaker()() as session:
        for table in (Request, Event, LLMCall):
            assert await session.scalar(select(func.count()).select_from(table)) == 1
    print(
        {
            "concurrent": kind,
            "deliveries": 3,
            "model_calls": model.calls,
            "counts": await effect_counts(results[0]["request_id"]),
        }
    )


@pytest.mark.parametrize("kind,content", [("спам", SPAM), ("жалоба", "Мастер не пришёл")])
async def test_final_checkpoint_failure(_clean_db, monkeypatch, kind, content):
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    model = Classifier(kind)
    original = AsyncPostgresSaver.aput

    async def fail(saver, config, checkpoint, metadata, versions):
        values = checkpoint["channel_values"]
        if values.get("status") in ("rejected", "escalated") and values["steps"][-1] == "finish":
            raise RuntimeError("controlled_final_checkpoint_failure")
        return await original(saver, config, checkpoint, metadata, versions)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncPostgresSaver, "aput", fail)
        with pytest.raises(RuntimeError, match="controlled_final_checkpoint_failure"):
            await submit(content, "checkpoint", client=model)
    async with get_sessionmaker()() as session:
        event = (await session.scalars(select(Event))).one()
        assert event.result is None
        event_id, run_id = str(event.id), str(event.run_id)
    result = await submit(content, "checkpoint", client=model)
    assert (result["event_id"], result["run_id"]) == (event_id, run_id)
    assert result["status"] == ("rejected" if kind == "спам" else "escalated")
    assert model.calls == 1
    assert await submit(content, "checkpoint", client=model) == result
    assert await effect_counts(result["request_id"]) == {
        "tickets": 0,
        "actions": 0,
        "confirms": 0,
        "outgoing": 0,
        "escalations": int(kind == "жалоба"),
    }


async def test_escalation_finalizer_is_atomic(_clean_db):
    from sqlalchemy.exc import DBAPIError

    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            text(
                "CREATE FUNCTION fail_escalation() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'controlled_finalize_failure'; END $$"
            )
        )
        await session.execute(
            text(
                "CREATE TRIGGER fail_escalation AFTER INSERT ON escalations FOR EACH ROW "
                "EXECUTE FUNCTION fail_escalation()"
            )
        )
    model = Classifier("жалоба")
    try:
        with pytest.raises(DBAPIError):
            await submit("Мастер не пришёл", "finalize", client=model)
        async with get_sessionmaker()() as session:
            event = (await session.scalars(select(Event))).one()
            req = await session.get(Request, event.request_id)
            assert event.result is None and req.status == "in_progress"
            assert req.route_decision is None and req.validation_outcome is None
            assert await session.scalar(text("SELECT count(*) FROM escalations")) == 0
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(text("DROP TRIGGER fail_escalation ON escalations"))
            await session.execute(text("DROP FUNCTION fail_escalation()"))
    result = await submit("Мастер не пришёл", "finalize", client=model)
    assert model.calls == 1 and result["status"] == "escalated"
    assert (await effect_counts(result["request_id"]))["escalations"] == 1
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                text(
                    "SELECT state_snapshot,operator_decision,operator_patch,operator_reason,"
                    "decided_by,decided_at FROM escalations"
                )
            )
        ).one()
        assert row[0]["route_reason"] == "жалоба"
        assert "Мастер не пришёл" not in json.dumps(row[0], ensure_ascii=False)
        assert all(value is None for value in row[1:])


async def test_request_still_requires_t01_policy(_clean_db):
    from tests.integration.test_t01 import TEXT

    model = Classifier("заявка", "срочный")
    result = await submit(TEXT, "no-policy", client=model)
    assert result["status"] == "escalated"
    assert result["route_reason"] == "guardrail:explicit_reviewed_t01_policy_required"
    assert model.calls == 1
    assert await effect_counts(result["request_id"]) == {
        "tickets": 0,
        "actions": 0,
        "confirms": 0,
        "outgoing": 0,
        "escalations": 1,
    }


@pytest.mark.parametrize(
    "bad_field,bad_value,reason",
    [
        ("state_schema_version", 999, "checkpoint_schema_mismatch"),
        ("run_id", "00000000-0000-0000-0000-000000000000", "checkpoint_identity_mismatch"),
    ],
)
async def test_incompatible_unfinished_checkpoint(_clean_db, client, bad_field, bad_value, reason):
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from app.core.config import get_settings
    from app.services.t01_workflow import STATE_SCHEMA_VERSION, CheckpointError

    response = await client.post(
        "/requests",
        headers={"X-API-Key": "test-key"},
        json={"channel": "form", "raw_text": "Мастер не пришёл", "message_id": "old-snapshot"},
    )
    rid = response.json()["id"]
    async with get_sessionmaker()() as session:
        event = (await session.scalars(select(Event))).one()
        values = {
            "request_id": rid,
            "event_id": str(event.id),
            "run_id": str(event.run_id),
            "state_schema_version": STATE_SCHEMA_VERSION,
        }
    values[bad_field] = bad_value
    dsn = get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")
    async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
        await saver.setup()
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = values
        versions = {key: saver.get_next_version(None, None) for key in values}
        checkpoint["channel_versions"] = versions
        config = {"configurable": {"thread_id": rid, "checkpoint_ns": ""}}
        await saver.aput(
            config, checkpoint, {"source": "input", "step": 0, "parents": {}}, versions
        )
        before = await saver.aget_tuple(config)
    model = Classifier("жалоба")
    with pytest.raises(CheckpointError, match=reason):
        await submit("Мастер не пришёл", "old-snapshot", client=model)
    assert model.calls == 0
    assert await effect_counts(rid) == {
        "tickets": 0,
        "actions": 0,
        "confirms": 0,
        "outgoing": 0,
        "escalations": 0,
    }
    async with get_sessionmaker()() as session:
        assert (await session.get(Request, rid)).status == "new"
        assert (await session.scalars(select(Event))).one().result is None
    async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
        after = await saver.aget_tuple(config)
        assert after.checkpoint == before.checkpoint


async def test_cli_storage_failure_redacts_private_parameters(_clean_db, monkeypatch, capsys):
    import argparse

    from app import run_t01

    private = "Телефон +7 921 000-11-22, ул. Учебная 10"
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            text(
                "CREATE FUNCTION fail_result() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'controlled_result_failure'; END $$"
            )
        )
        await session.execute(
            text(
                "CREATE TRIGGER fail_result BEFORE UPDATE OF result ON workflow_events "
                "FOR EACH ROW "
                "EXECUTE FUNCTION fail_result()"
            )
        )
    model = Classifier("жалоба")
    monkeypatch.setattr(run_t01, "get_llm_client", lambda: model)
    try:
        code = await run_t01.run(
            argparse.Namespace(
                text="Мастер не пришёл. " + private, message_id="private-error", t01_policy=False
            )
        )
        output = capsys.readouterr()
        assert code == 1
        assert json.loads(output.out) == {
            "error": "workflow_storage_error",
            "status": "not_completed",
        }
        assert private not in output.out + output.err
        assert "parameters" not in output.out + output.err
        assert "UPDATE workflow_events" not in output.out + output.err
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(text("DROP TRIGGER fail_result ON workflow_events"))
            await session.execute(text("DROP FUNCTION fail_result()"))
    result = await submit("Мастер не пришёл. " + private, "private-error", client=model)
    assert model.calls == 1 and result["status"] == "escalated"
    assert (await effect_counts(result["request_id"]))["escalations"] == 1


async def test_urgent_t01_preserves_effects(_clean_db):
    from tests.integration.test_t01 import TEXT, Model, seed

    class UrgentModel(Model):
        async def complete(self, messages, **kwargs):
            result = await super().complete(messages, **kwargs)
            if kwargs.get("schema") and kwargs["schema"].__name__ == "Classification":
                result.structured["priority"] = "срочный"
            return result

    await seed()
    model = UrgentModel()
    result = await submit(TEXT, "urgent-t01", client=model, t01_policy=True)
    assert result["status"] == "done" and result["route_decision"] == "авто"
    assert result["checks"]["check_price"]["data"]["amount"] == "2500.00"
    counts = await effect_counts(result["request_id"])
    assert counts == {"tickets": 1, "actions": 2, "confirms": 1, "outgoing": 1, "escalations": 0}
    assert await submit(TEXT, "urgent-t01", client=model, t01_policy=True) == result
    assert len(model.calls) == 5
    print(
        json.dumps(
            {"scenario": "T01", "steps": result["steps"], "amount": "2500.00", "effects": counts},
            ensure_ascii=False,
        )
    )

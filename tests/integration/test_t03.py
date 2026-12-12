"""T03 uses real SQL retrieval, citation validation, graph and persisted effects."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, text

from app.core.llm.base import LLMError, LLMResult
from app.db.session import get_sessionmaker
from app.models import Action, Event, LLMCall, Message
from app.run_t01 import submit
from app.services import retrieval, t01_workflow
from app.services.retrieval import AccessContext
from tests.integration.test_indexing import MANIFEST, FakeEmbedder, factory, index, load
from tests.integration.test_t02_t04 import effect_counts

QUESTION = "Какой срок гарантии на выполненные работы?"
QUOTE = "Гарантия на выполненные работы — 12 месяцев с даты акта."


class QuestionModel:
    def __init__(self, mode="supported", mutate=None, kind="вопрос", priority="средний"):
        self.mode, self.mutate = mode, mutate
        self.kind, self.priority = kind, priority
        self.calls = []
        self.payloads = []

    async def complete(self, messages, *, schema=None, tools=None, **kwargs):
        assert tools is None, "question must not run application tools"
        self.calls.append(schema.__name__)
        if schema.__name__ == "Classification":
            value = {"req_type": self.kind, "priority": self.priority}
        else:
            assert schema.__name__ == "EvidenceDecision", "question must not extract fields"
            payload = json.loads(messages[-1]["content"])
            self.payloads.append(payload)
            chunks = payload["chunks"]
            assert chunks
            if self.mutate:
                await self.mutate()
            if self.mode == "llm_error":
                raise LLMError("provider_error", model="controlled-t03")
            evidence = [{"chunk_id": chunks[0]["chunk_id"], "quote": QUOTE}]
            decision = "supported"
            if self.mode == "no_evidence":
                decision, evidence = "no_evidence", []
            elif self.mode == "conflict":
                decision = "conflict"
                evidence = [{"chunk_id": c["chunk_id"], "quote": c["text"]} for c in chunks]
            elif self.mode == "unknown_citation":
                evidence[0]["chunk_id"] = "invented-chunk"
            elif self.mode == "unverified_quote":
                evidence[0]["quote"] = "Гарантия составляет сто лет."
            value = {"decision": decision, "evidence": evidence}
        return LLMResult(
            structured=value,
            model="controlled-t03",
            latency_ms=1,
            tokens_in=100,
            tokens_out=20,
        )


async def seed(session, monkeypatch, *files):
    embedder = FakeEmbedder()
    ids = await load(session, MANIFEST, *(files or ("warranty-1.md",)))
    for doc_id in ids:
        await index(session, doc_id, embedder)
    monkeypatch.setattr(retrieval, "get_embedder", lambda: embedder)
    return ids


async def assert_effects(result, *, reply=0, escalation=0):
    assert await effect_counts(result["request_id"]) == {
        "tickets": 0,
        "actions": reply,
        "confirms": 0,
        "outgoing": reply,
        "escalations": escalation,
    }


async def test_warranty_answer_real_rag(session, monkeypatch):
    await seed(session, monkeypatch)
    extract = Mock(side_effect=AssertionError("no extraction for questions"))
    checks = AsyncMock(side_effect=AssertionError("no SQL business checks for questions"))
    monkeypatch.setattr(t01_workflow, "grounded", extract)
    monkeypatch.setattr(t01_workflow, "read_check", checks)
    model = QuestionModel()
    result = await submit(QUESTION, "t03-success", client=model)
    assert result["status"] == "done"
    assert result["route_decision"] == "авто"
    assert result["validation_outcome"] == "ок:не_заявка"
    assert result["route_reason"] == "ответ_по_источникам"
    assert model.calls == ["Classification", "EvidenceDecision"]
    await assert_effects(result, reply=1)
    async with get_sessionmaker()() as reader:
        message = (await reader.scalars(select(Message).where(Message.direction == "out"))).one()
        assert message.kind == "reply" and QUOTE in message.text
        assert "warranty" in message.text
        action = (await reader.scalars(select(Action))).one()
        assert action.status == "done"
        assert str(action.id) in result["action_ids"]
        saved = (await reader.scalars(select(Event))).one().result
        assert all(saved[key] == value for key, value in result.items())
        calls = list(await reader.scalars(select(LLMCall)))
        assert len(calls) == 2
        assert {str(c.id) for c in calls} == set(result["call_ids"])
        assert all(str(c.run_id) == result["run_id"] for c in calls)
        assert all(c.request_id == result["request_id"] for c in calls)
        assert sum(c.tokens_in for c in calls) == 200
        assert sum(c.tokens_out for c in calls) == 40
        print(
            "T03_SUCCESS="
            + json.dumps(
                {
                    "steps": result["steps"],
                    "reply": message.text,
                    "calls": len(calls),
                    "action_id": str(action.id),
                },
                ensure_ascii=False,
            )
        )
    assert await submit(QUESTION, "t03-success", client=model) == result
    assert len(model.calls) == 2
    extract.assert_not_called()
    checks.assert_not_called()


@pytest.mark.parametrize(
    "mode,diagnostic",
    [
        ("no_evidence", "no_evidence"),
        ("conflict", "conflict"),
        ("unknown_citation", "unknown_citation"),
        ("unverified_quote", "unverified_quote"),
        ("llm_error", "llm_provider_error"),
    ],
)
async def test_unconfirmed_answer_escalates(session, monkeypatch, mode, diagnostic):
    files = ("conflict-a-1.md", "conflict-b-1.md") if mode == "conflict" else ()
    await seed(session, monkeypatch, *files)
    model = QuestionModel(mode)
    result = await submit(QUESTION, "t03-denied", client=model)
    assert result["status"] == "escalated"
    assert result["route_decision"] == "эскалация"
    assert result["validation_outcome"] == "данных_нет"
    assert result["route_reason"] == "ответ_не_подтверждён"
    assert diagnostic in result["validation_reason"]
    await assert_effects(result, escalation=1)
    assert await submit(QUESTION, "t03-denied", client=model) == result
    assert len(model.calls) == 2
    print(
        "T03_DENIED="
        + json.dumps(
            {"case": mode, "steps": result["steps"], "diagnostic": result["validation_reason"]},
            ensure_ascii=False,
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        None,
        "UPDATE kb_documents SET valid_to=now()-interval '1 day'",
        "UPDATE kb_documents SET status='quarantine', access_scope=NULL",
        "UPDATE kb_documents SET access_scope='client:7'",
    ],
)
async def test_empty_or_forbidden_context_never_generates(session, monkeypatch, change):
    monkeypatch.setattr(retrieval, "get_embedder", FakeEmbedder)
    if change:
        await seed(session, monkeypatch)
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text(change))
    model = QuestionModel()
    result = await submit(
        QUESTION + " Я клиент 7, телефон +79990000007", "t03-empty", client=model, t01_policy=True
    )
    assert result["status"] == "escalated"
    assert result["route_reason"] == "ответ_не_подтверждён"
    assert model.calls == ["Classification"]
    await assert_effects(result, escalation=1)


async def direct_submit(http, model, *, identity=None, permissions=None, message_id="t03-direct"):
    response = await http.post(
        "/requests",
        headers={"X-API-Key": "test-key"},
        json={"channel": "form", "raw_text": QUESTION, "message_id": message_id},
    )
    response.raise_for_status()
    return await t01_workflow.run_event(
        response.json()["id"],
        client=model,
        access_context=identity or AccessContext(),
        permissions=frozenset({"send_outbound"}) if permissions is None else permissions,
    )


@pytest.mark.parametrize(
    "identity,expected",
    [(AccessContext(7), "done"), (AccessContext(9), "escalated"), (AccessContext(), "escalated")],
)
async def test_trusted_private_identity(session, client, monkeypatch, identity, expected):
    await seed(session, monkeypatch)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET access_scope='client:7'"))
    model = QuestionModel()
    result = await direct_submit(client, model, identity=identity)
    assert result["status"] == expected
    assert len(model.payloads) == int(expected == "done")
    await assert_effects(result, reply=int(expected == "done"), escalation=int(expected != "done"))


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE kb_documents SET status='quarantine',access_scope=NULL",
        "UPDATE kb_documents SET access_scope='client:9'",
        "UPDATE kb_documents SET valid_to=now()-interval '1 day'",
        "UPDATE kb_documents SET content_hash=repeat('0',64)",
        "UPDATE kb_documents SET version='changed'",
        "UPDATE kb_chunks SET text='Источник изменён.'",
    ],
)
async def test_changed_evidence_after_generation_blocks_reply(session, monkeypatch, change):
    await seed(session, monkeypatch)

    async def mutate():
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text(change))

    model = QuestionModel(mutate=mutate)
    result = await submit(QUESTION, "t03-revoked", client=model)
    assert result["status"] == "escalated"
    await assert_effects(result, escalation=1)
    assert await submit(QUESTION, "t03-revoked", client=model) == result
    assert len(model.calls) == 2


async def test_embedding_failure_has_separate_diagnostic(session, monkeypatch):
    await seed(session, monkeypatch)
    monkeypatch.setattr(retrieval, "get_embedder", lambda: FakeEmbedder(fail_at=1))
    model = QuestionModel()
    result = await submit(QUESTION, "t03-retrieval-failed", client=model)
    assert result["status"] == "escalated"
    assert "embedding_failed" in result["validation_reason"]
    assert model.calls == ["Classification"]
    await assert_effects(result, escalation=1)


async def test_missing_send_permission(session, client, monkeypatch):
    await seed(session, monkeypatch)
    result = await direct_submit(client, QuestionModel(), permissions=frozenset())
    assert result["status"] == "escalated"
    await assert_effects(result, escalation=1)


async def test_concurrent_question_has_one_effect(session, monkeypatch):
    await seed(session, monkeypatch)
    model = QuestionModel()
    results = await asyncio.gather(*(submit(QUESTION, "t03-race", client=model) for _ in range(3)))
    assert results[0] == results[1] == results[2]
    assert results[0]["status"] == "done" and len(model.calls) == 2
    await assert_effects(results[0], reply=1)


async def test_reply_commit_before_checkpoint_recovers_action(session, monkeypatch):
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    await seed(session, monkeypatch)
    model = QuestionModel()
    original = AsyncPostgresSaver.aput

    async def fail(saver, config, checkpoint, metadata, versions):
        if checkpoint["channel_values"].get("status") == "done":
            raise RuntimeError("controlled_reply_checkpoint_failure")
        return await original(saver, config, checkpoint, metadata, versions)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncPostgresSaver, "aput", fail)
        with pytest.raises(RuntimeError, match="controlled_reply_checkpoint_failure"):
            await submit(QUESTION, "t03-checkpoint", client=model)
    async with get_sessionmaker()() as reader:
        action = (await reader.scalars(select(Action))).one()
        original_action_id = str(action.id)
        assert action.status == "done"
        assert (await reader.scalars(select(Event))).one().result is None
    result = await submit(QUESTION, "t03-checkpoint", client=model)
    assert result["status"] == "done" and result["action_ids"] == [original_action_id]
    assert len(model.calls) == 2
    await assert_effects(result, reply=1)


async def test_replay_revocation_redacts_all_derived_content(session, client, monkeypatch):
    await seed(session, monkeypatch)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET access_scope='client:7'"))
    model = QuestionModel()
    result = await direct_submit(client, model, identity=AccessContext(7))
    assert result["status"] == "done"
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET status='quarantine',access_scope=NULL"))
    repeated = await direct_submit(client, model, identity=AccessContext(7))
    payload = json.dumps(repeated, ensure_ascii=False)
    assert QUOTE not in payload and "warranty" not in payload
    assert len(model.calls) == 2
    await assert_effects(result, reply=1)


@pytest.mark.parametrize("kind,priority", [(None, "средний"), ("вопрос", None)])
async def test_unconfirmed_classification_skips_rag(session, monkeypatch, kind, priority):
    await seed(session, monkeypatch)
    model = QuestionModel(kind=kind, priority=priority)
    result = await submit(QUESTION, "t03-classification", client=model)
    assert result["status"] == "escalated"
    assert model.calls == ["Classification"]
    assert "retrieve" not in result["steps"]


async def test_retrieval_database_failure_is_not_empty_evidence(session, monkeypatch):
    await seed(session, monkeypatch)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("ALTER TABLE kb_chunks RENAME TO kb_chunks_unavailable"))
    try:
        result = await submit(QUESTION, "t03-storage", client=QuestionModel())
        assert result["status"] == "escalated"
        assert "database_unavailable" in result["validation_reason"]
        await assert_effects(result, escalation=1)
    finally:
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text("ALTER TABLE kb_chunks_unavailable RENAME TO kb_chunks"))


@pytest.mark.parametrize("source_failure", [False, True])
async def test_escalation_storage_failure_not_reported_saved(session, monkeypatch, source_failure):
    from sqlalchemy.exc import DBAPIError

    await seed(session, monkeypatch)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(
            text(
                "CREATE FUNCTION fail_t03_escalation() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'controlled_t03_storage_failure'; END $$"
            )
        )
        await writer.execute(
            text(
                "CREATE TRIGGER fail_t03_escalation BEFORE INSERT ON escalations FOR EACH ROW "
                "EXECUTE FUNCTION fail_t03_escalation()"
            )
        )

    async def unavailable():
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text("ALTER TABLE kb_chunks RENAME TO kb_chunks_unavailable"))

    model = QuestionModel(mutate=unavailable) if source_failure else QuestionModel("no_evidence")
    try:
        with pytest.raises(DBAPIError):
            await submit(QUESTION, "t03-failed-escalation", client=model)
        async with get_sessionmaker()() as reader:
            event = (await reader.scalars(select(Event))).one()
            assert event.result is None
            assert (await effect_counts(event.request_id))["escalations"] == 0
    finally:
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text("DROP TRIGGER fail_t03_escalation ON escalations"))
            await writer.execute(text("DROP FUNCTION fail_t03_escalation()"))
            if source_failure:
                await writer.execute(text("ALTER TABLE kb_chunks_unavailable RENAME TO kb_chunks"))
    result = await submit(QUESTION, "t03-failed-escalation", client=model)
    assert result["status"] == "escalated" and len(model.calls) == 2
    await assert_effects(result, escalation=1)


async def test_private_replay_as_anonymous_is_redacted(session, client, monkeypatch):
    await seed(session, monkeypatch)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET access_scope='client:7'"))
    model = QuestionModel()
    result = await direct_submit(client, model, identity=AccessContext(7))
    assert result["status"] == "done"
    repeated = await direct_submit(client, model)
    payload = json.dumps(repeated, ensure_ascii=False)
    assert QUOTE not in payload and "warranty" not in payload
    assert len(model.calls) == 2
    await assert_effects(result, reply=1)


async def test_revocation_after_reply_commit_before_checkpoint(session, monkeypatch):
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    await seed(session, monkeypatch)
    model = QuestionModel()
    original = AsyncPostgresSaver.aput

    async def fail(saver, config, checkpoint, metadata, versions):
        if checkpoint["channel_values"].get("status") == "done":
            raise RuntimeError("controlled_reply_checkpoint_failure")
        return await original(saver, config, checkpoint, metadata, versions)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncPostgresSaver, "aput", fail)
        with pytest.raises(RuntimeError, match="controlled_reply_checkpoint_failure"):
            await submit(QUESTION, "t03-checkpoint-revoked", client=model)
    async with get_sessionmaker()() as reader:
        action = (await reader.scalars(select(Action))).one()
        original_action_id = str(action.id)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET status='quarantine',access_scope=NULL"))
    result = await submit(QUESTION, "t03-checkpoint-revoked", client=model)
    assert result["status"] == "done"
    assert result["action_ids"] == [original_action_id]
    assert QUOTE not in json.dumps(result, ensure_ascii=False)
    assert len(model.calls) == 2
    await assert_effects(result, reply=1)


async def test_checkpointed_retrieval_cannot_grant_generation_access(session, monkeypatch):
    from app.services import answering

    await seed(session, monkeypatch)
    model = QuestionModel()
    original = answering.answer

    async def crash(*args, **kwargs):
        raise RuntimeError("controlled_before_generation")

    with monkeypatch.context() as patch:
        patch.setattr(answering, "answer", crash)
        with pytest.raises(RuntimeError, match="controlled_before_generation"):
            await submit(QUESTION, "t03-retrieved", client=model)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET status='quarantine',access_scope=NULL"))
    monkeypatch.setattr(answering, "answer", original)
    result = await submit(QUESTION, "t03-retrieved", client=model)
    assert result["status"] == "escalated"
    assert model.calls == ["Classification"]
    assert not model.payloads
    await assert_effects(result, escalation=1)


async def test_reply_trigger_revocation_rolls_back_both_effects(session, monkeypatch):
    await seed(session, monkeypatch)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(
            text(
                "CREATE FUNCTION revoke_on_t03_reply() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN IF NEW.kind='reply' THEN "
                "UPDATE kb_documents SET status='quarantine',access_scope=NULL; "
                "END IF; RETURN NEW; END $$"
            )
        )
        await writer.execute(
            text(
                "CREATE TRIGGER revoke_on_t03_reply AFTER INSERT ON messages FOR EACH ROW "
                "EXECUTE FUNCTION revoke_on_t03_reply()"
            )
        )
    try:
        result = await submit(QUESTION, "t03-trigger", client=QuestionModel())
        assert result["status"] == "escalated"
        await assert_effects(result, escalation=1)
    finally:
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text("DROP TRIGGER revoke_on_t03_reply ON messages"))
            await writer.execute(text("DROP FUNCTION revoke_on_t03_reply()"))


def test_blocking_guardrail_precedes_question_retrieval():
    from app.services.workflow_routing import classification_branch

    assert (
        classification_branch(
            {
                "classification": {"req_type": "вопрос", "priority": "средний"},
                "guardrail_reason": "controlled_policy_denied",
            }
        )
        == "route"
    )


@pytest.mark.parametrize("phase", ["after_retrieval", "after_generation"])
async def test_source_verification_sql_failure_escalates(
    session, client, monkeypatch, caplog, phase
):
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    from app.models import Request
    from app.run_t01 import public_result

    await seed(session, monkeypatch)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET access_scope='client:7'"))
    renamed = False

    async def unavailable():
        nonlocal renamed
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text("ALTER TABLE kb_chunks RENAME TO kb_chunks_unavailable"))
        renamed = True

    original = retrieval.retrieve
    if phase == "after_retrieval":

        async def retrieve_then_fail(*args, **kwargs):
            chunks = await original(*args, **kwargs)
            await unavailable()
            return chunks

        monkeypatch.setattr(retrieval, "retrieve", retrieve_then_fail)
    model = QuestionModel(mutate=unavailable if phase == "after_generation" else None)
    try:
        result = await direct_submit(client, model, identity=AccessContext(7))
        assert result["status"] == "escalated"
        assert result["route_decision"] == "эскалация"
        assert result["validation_outcome"] == "данных_нет"
        assert result["route_reason"] == "ответ_не_подтверждён"
        assert result["validation_reason"] == "sources_database_unavailable"
        expected_calls = ["Classification"]
        if phase == "after_generation":
            expected_calls.append("EvidenceDecision")
        assert model.calls == expected_calls
        assert len(model.payloads) == int(phase == "after_generation")
        await assert_effects(result, escalation=1)
        async with get_sessionmaker()() as reader:
            event = (await reader.scalars(select(Event))).one()
            request = await reader.get(Request, event.request_id)
            assert request.status == "escalated"
            assert event.result["status"] == "escalated"
            calls = list(await reader.scalars(select(LLMCall)))
            assert {str(call.id) for call in calls} == set(result["call_ids"])
            assert len(calls) == len(expected_calls)
            errors = (
                await reader.execute(
                    text("SELECT type, blob FROM checkpoint_writes WHERE channel='__error__'")
                )
            ).all()
        error_trace = [
            JsonPlusSerializer().loads_typed((row.type, bytes(row.blob))) for row in errors
        ]
        diagnostics = (
            json.dumps(
                [result, public_result(result), error_trace, event.result.get("trace", [])],
                ensure_ascii=False,
            )
            + caplog.text
        )
        for forbidden in (
            QUOTE,
            "warranty",
            "[SQL:",
            "[parameters:",
            "Traceback",
            "UndefinedTable",
        ):
            assert forbidden not in diagnostics
        # Replay while KB is still unavailable must return the saved escalation.
        assert await direct_submit(client, model, identity=AccessContext(7)) == result
        assert model.calls == expected_calls
        await assert_effects(result, escalation=1)
        print(
            "T03_SQL_VERIFICATION="
            + json.dumps(
                {
                    "phase": phase,
                    "steps": result["steps"],
                    "status": result["status"],
                    "diagnostic": result["validation_reason"],
                    "calls": model.calls,
                    "effects": await effect_counts(result["request_id"]),
                },
                ensure_ascii=False,
            )
        )
    finally:
        if renamed:
            async with factory(session)() as writer, writer.begin():
                await writer.execute(text("ALTER TABLE kb_chunks_unavailable RENAME TO kb_chunks"))
    # Restoring KB cannot expose the previously rejected prepared answer.
    assert await direct_submit(client, model, identity=AccessContext(7)) == result
    assert model.calls == expected_calls
    await assert_effects(result, escalation=1)

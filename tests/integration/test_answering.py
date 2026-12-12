"""Controlled generation is separate from tests explicitly enabling paid live calls."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.llm.base import LLMError, LLMResult
from app.core.llm.factory import close_llm_client
from app.core.llm.openai import OpenAIClient
from app.models import KBDocument, LLMCall, Request
from app.services.answering import PROMPT_VERSION, AnswerError, answer, ask
from app.services.chunking import chunk_document, metadata_from_document
from app.services.embeddings import get_embedder
from app.services.llm_usage import record_llm_call
from app.services.retrieval import AccessContext, Candidate, RetrievalFilters, retrieve
from tests.integration.test_indexing import MANIFEST, NOW, factory, index, load, rows

HOURS = "Приём обращений ежедневно с 09:00 до 21:00, включая субботу и воскресенье."


def chunk(uid="faq-id", source="faq", doc_id=1, quote=HOURS):
    return Candidate(
        chunk_id=uid,
        doc_id=doc_id,
        source_id=source,
        version="1",
        section="Общий FAQ / hours",
        page=None,
        section_refs=[{"section": "hours"}],
        text=quote,
        score=0.3,
    )


class ControlledClient:
    def __init__(self, response):
        self.response = response
        self.messages = []

    async def complete(self, messages, **kwargs):
        self.messages.append(messages)
        if isinstance(self.response, LLMError):
            raise self.response
        return LLMResult(
            structured=self.response,
            tokens_in=100,
            tokens_out=20,
            model="controlled-test",
            latency_ms=1,
        )


@pytest.mark.parametrize(
    "question,quote,section",
    [
        (
            "Можно оплатить картой?",
            "Оплата после выполнения работ; принимаются наличные и банковские карты.",
            "Общий FAQ / payment",
        ),
        ("Работаете в выходные?", HOURS, "Общий FAQ / hours"),
    ],
)
async def test_real_faq_quote_section(session, question, quote, section):
    [doc_id] = await load(session, MANIFEST, "faq-1.md")
    document = await session.get(KBDocument, doc_id)
    assert document is not None
    chunks = chunk_document(document.text, metadata_from_document(document))
    merged = next(c for c in chunks if quote in c.text)
    assert len(merged.section_refs) > 1
    candidate = Candidate(
        chunk_id=merged.id,
        doc_id=merged.doc_id,
        source_id=merged.source_id,
        version=merged.version,
        section=merged.section,
        page=merged.page,
        section_refs=[ref.model_dump() for ref in merged.section_refs],
        text=merged.text,
        score=1.0,
    )
    result = await answer(
        question,
        [candidate],
        client=ControlledClient(
            {"decision": "supported", "evidence": [{"chunk_id": merged.id, "quote": quote}]}
        ),
        sessions=factory(session),
    )
    assert result.text == quote and result.found
    assert result.sources[0].chunk_id == merged.id
    assert result.sources[0].section == section


async def test_supported_quote_and_current_context_only(session: AsyncSession):
    client = ControlledClient(
        {"decision": "supported", "evidence": [{"chunk_id": "faq-id", "quote": HOURS}]}
    )
    result = await answer(
        "Работаете в выходные?", [chunk()], client=client, sessions=factory(session)
    )
    assert result.found and result.text == HOURS and result.reason == "supported"
    assert result.sources[0].version == "1" and result.sources[0].section_refs == [
        {"section": "hours"}
    ]
    payload = json.loads(client.messages[0][1]["content"])
    assert [c["chunk_id"] for c in payload["chunks"]] == ["faq-id"]
    assert payload["question"] == "Работаете в выходные?"
    ledger = await rows(session, "SELECT * FROM llm_calls")
    assert len(ledger) == 1 and ledger[0]["prompt_version"] == PROMPT_VERSION
    assert ledger[0]["tokens_in"] == 100 and ledger[0]["cost"] is None
    assert ledger[0]["estimated"] and ledger[0]["error"] is None
    # Same client, fresh request: a previous reference cannot leak into this answer.
    with pytest.raises(AnswerError, match="unknown_citation"):
        await answer(
            "Other",
            [chunk("other-id", "other", 2, "Other text")],
            client=client,
            sessions=factory(session),
        )
    assert "faq-id" not in client.messages[1][1]["content"]


@pytest.mark.parametrize(
    "decision,expected",
    [
        (
            {"decision": "supported", "evidence": [{"chunk_id": "invented", "quote": HOURS}]},
            "unknown_citation",
        ),
        (
            {
                "decision": "supported",
                "evidence": [{"chunk_id": "faq-id", "quote": "Круглосуточно."}],
            },
            "unverified_quote",
        ),
        ({"decision": "supported", "evidence": []}, "missing_evidence"),
        (
            {"decision": "conflict", "evidence": [{"chunk_id": "faq-id", "quote": HOURS}]},
            "missing_conflict_sources",
        ),
        ({"decision": "nonsense", "evidence": []}, "invalid_output"),
    ],
)
async def test_invalid_model_output_is_not_no_evidence(session, decision, expected):
    with pytest.raises(AnswerError, match=expected):
        await answer(
            "Question", [chunk()], client=ControlledClient(decision), sessions=factory(session)
        )
    [record] = await rows(session, "SELECT error,tokens_in FROM llm_calls")
    assert record == {"error": expected, "tokens_in": 100}


async def test_no_evidence_conflict_and_provider_failure(session):
    sessions = factory(session)
    no = await answer(
        "Глубина бурения?",
        [chunk()],
        client=ControlledClient({"decision": "no_evidence", "evidence": []}),
        sessions=sessions,
    )
    assert not no.found and no.reason == "no_evidence" and no.sources == []
    empty = await answer("Question", [], sessions=sessions)
    assert empty.reason == "no_evidence"
    a = chunk("a", "source-a", 1, "Интервал 10:00–12:00.")
    b = chunk("b", "source-b", 2, "Интервал 14:00–16:00.")
    conflict = await answer(
        "Какой интервал?",
        [a, b],
        client=ControlledClient(
            {
                "decision": "conflict",
                "evidence": [{"chunk_id": c.chunk_id, "quote": c.text} for c in (a, b)],
            }
        ),
        sessions=sessions,
    )
    assert not conflict.found and conflict.reason == "conflict"
    assert {s.source_id for s in conflict.sources} == {"source-a", "source-b"}
    assert "10:00" not in conflict.text and "14:00" not in conflict.text
    with pytest.raises(AnswerError, match="llm_provider_error"):
        await answer(
            "Question",
            [chunk()],
            client=ControlledClient(LLMError("provider_error", model="controlled-test")),
            sessions=sessions,
        )
    ledger = await rows(session, "SELECT error,cost,estimated FROM llm_calls ORDER BY created_at")
    assert len(ledger) == 3  # empty context made no call
    assert ledger[-1] == {"error": "provider_error", "cost": None, "estimated": True}


async def test_invalid_json_adapter_is_accounted(session):
    client = OpenAIClient(
        model="test",
        api_key=SecretStr("unit-key"),
        base_url="https://provider.test/v1",
        timeout=1,
        max_tokens=50,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "model": "test",
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7},
                    "choices": [{"finish_reason": "stop", "message": {"content": "bad json"}}],
                },
            )
        ),
    )
    try:
        with pytest.raises(AnswerError, match="llm_invalid_output"):
            await answer("Question", [chunk()], client=client, sessions=factory(session))
    finally:
        await client.aclose()
    assert await rows(session, "SELECT error,tokens_in,tokens_out FROM llm_calls") == [
        {"error": "invalid_output", "tokens_in": 11, "tokens_out": 7}
    ]


async def test_accounting_idempotency_aggregate_and_unknown(session, monkeypatch):
    monkeypatch.setattr(
        get_settings(), "llm_prices", {"test": {"input": Decimal(5), "output": Decimal(10)}}
    )
    async with factory(session)() as writer, writer.begin():
        writer.add(
            Request(
                id="REQ-ACCOUNTING",
                channel="web",
                thread_key="thread",
                idem_key="idem",
                raw_text="test",
            )
        )
    call_id = uuid4()
    first = LLMResult(model="test", latency_ms=1, tokens_in=1000, tokens_out=500, text="ok")
    args = ("REQ-ACCOUNTING", "rag_answer", 1, call_id, PROMPT_VERSION, first)
    for _ in range(2):
        await record_llm_call(*args, model="test", latency_ms=1, sessions=factory(session))
    second = first.model_copy(update={"tokens_in": 2000, "tokens_out": 1000})
    await record_llm_call(
        "REQ-ACCOUNTING",
        "rag_answer",
        1,
        uuid4(),
        PROMPT_VERSION,
        second,
        model="test",
        latency_ms=1,
        sessions=factory(session),
    )
    unknown = first.model_copy(update={"tokens_in": None, "tokens_out": None})
    await record_llm_call(
        "REQ-ACCOUNTING",
        "rag_answer",
        1,
        uuid4(),
        PROMPT_VERSION,
        unknown,
        model="test",
        latency_ms=1,
        sessions=factory(session),
    )
    assert await rows(session, "SELECT cost_total FROM requests") == [
        {"cost_total": Decimal("0.03")}
    ]
    records = await rows(session, "SELECT cost,estimated,error FROM llm_calls ORDER BY created_at")
    assert len(records) == 3
    assert records[-1] == {"cost": None, "estimated": True, "error": "usage_unavailable"}


@pytest.mark.live
@pytest.mark.skipif(os.getenv("RUN_EMBEDDING_LIVE") != "1", reason="real embedding weights")
async def test_real_retrieve_with_controlled_generation(session):
    entries = json.loads(MANIFEST.read_text())
    ids = await load(session, MANIFEST, *(e["file"] for e in entries))
    for doc_id in ids:
        await index(session, doc_id, get_embedder())
    scenarios = [
        ("Работаете в выходные?", "supported"),
        ("Какова глубина бурения?", "no_evidence"),
        ("Какой интервал приёма для учебной заявки X?", "conflict"),
    ]
    for question, expected in scenarios:
        candidates = await retrieve(
            question,
            access_context=AccessContext(),
            filters=RetrievalFilters(as_of=NOW),
            sessions=factory(session),
        )
        assert len(candidates) == 5
        evidence = []
        if expected == "supported":
            faq = next(c for c in candidates if c.source_id == "faq" and HOURS in c.text)
            evidence = [{"chunk_id": faq.chunk_id, "quote": HOURS}]
        if expected == "conflict":
            for source, quote in [
                ("conflict-a", "Для учебной заявки X интервал приёма — 10:00–12:00."),
                ("conflict-b", "Для учебной заявки X интервал приёма — 14:00–16:00."),
            ]:
                c = next(c for c in candidates if c.source_id == source)
                evidence.append({"chunk_id": c.chunk_id, "quote": quote})
        client = ControlledClient({"decision": expected, "evidence": evidence})
        result = await ask(
            question,
            access_context=AccessContext(),
            filters=RetrievalFilters(as_of=NOW),
            sessions=factory(session),
            client=client,
        )
        assert result.reason == expected and result.found == (expected == "supported")
        payload = json.loads(client.messages[0][1]["content"])
        assert {c["chunk_id"] for c in payload["chunks"]} == {c.chunk_id for c in candidates}
        assert not any(c["source_id"].startswith("contract-") for c in payload["chunks"])
        print(
            "CONTROLLED_GENERATION="
            + json.dumps({"query": question, "answer": result.model_dump()}, ensure_ascii=False)
        )


@pytest.mark.live
@pytest.mark.skipif(os.getenv("RUN_LLM_LIVE") != "1", reason="explicit paid live generation opt-in")
async def test_live_grounded_generation(session):
    ids = await load(session, MANIFEST, *(e["file"] for e in json.loads(MANIFEST.read_text())))
    for doc_id in ids:
        await index(session, doc_id, get_embedder())
    try:
        for question, expected in [
            ("Работаете в выходные?", "supported"),
            ("Какова глубина бурения?", "no_evidence"),
            ("Какой интервал приёма для учебной заявки X?", "conflict"),
        ]:
            result = await ask(
                question,
                access_context=AccessContext(),
                filters=RetrievalFilters(as_of=NOW),
                sessions=factory(session),
            )
            print(
                "LIVE_GENERATION="
                + json.dumps(
                    {
                        "query": question,
                        "prompt_version": PROMPT_VERSION,
                        "answer": result.model_dump(),
                    },
                    ensure_ascii=False,
                )
            )
            assert result.reason == expected
            if expected == "supported":
                assert HOURS in result.text
                assert any(s.source_id == "faq" and s.version == "1" for s in result.sources)
            if expected == "conflict":
                assert {"conflict-a", "conflict-b"} <= {s.source_id for s in result.sources}
        async with factory(session)() as reader:
            calls = list(await reader.scalars(select(LLMCall)))
            assert len(calls) == 3
    finally:
        await close_llm_client()


def test_0005_preserves_existing_request(_schema):
    import asyncio

    from alembic import command
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from tests.conftest import _alembic_config

    async def sql(statement):
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement))
                return [dict(row) for row in result.mappings()] if result.returns_rows else []
        finally:
            await engine.dispose()

    cfg = _alembic_config()
    command.downgrade(cfg, "0004")
    try:
        asyncio.run(
            sql(
                "INSERT INTO requests(id,channel,thread_key,idem_key,status,raw_text) "
                "VALUES('REQ-BEFORE-0005','web','migration-thread','migration-idem','new','existing')"
            )
        )
        before = asyncio.run(
            sql("SELECT id,status,raw_text FROM requests WHERE id='REQ-BEFORE-0005'")
        )
        command.upgrade(cfg, "head")
        assert (
            asyncio.run(sql("SELECT id,status,raw_text FROM requests WHERE id='REQ-BEFORE-0005'"))
            == before
        )
        assert asyncio.run(sql("SELECT cost_total FROM requests WHERE id='REQ-BEFORE-0005'")) == [
            {"cost_total": Decimal(0)}
        ]
        assert asyncio.run(sql("SELECT id FROM llm_calls")) == []
    finally:
        command.upgrade(cfg, "head")
        # 0008 backfills dialogue identities for this legacy request.
        asyncio.run(sql("DELETE FROM workflow_events WHERE request_id='REQ-BEFORE-0005'"))
        asyncio.run(sql("DELETE FROM messages WHERE request_id='REQ-BEFORE-0005'"))
        asyncio.run(sql("DELETE FROM requests WHERE id='REQ-BEFORE-0005'"))

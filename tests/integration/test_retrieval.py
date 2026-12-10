"""M5.5/M5.10: PostgreSQL eligibility before top-k; no client-supplied authority."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.embeddings import get_embedder
from app.services.retrieval import AccessContext, RetrievalError, RetrievalFilters, retrieve
from tests.integration.test_indexing import MANIFEST, NOW, FakeEmbedder, factory, index, load, rows


@pytest.fixture
def server_contexts() -> dict[str, AccessContext]:
    # Trusted server identities, never derived from message/phone/user filters.
    return {"7": AccessContext(7), "9": AccessContext(9), "anonymous": AccessContext()}


class PublicEmbedder(FakeEmbedder):
    def encode(self, texts: list[str]) -> list[list[float]]:
        return [[0.8, 0.6] + [0.0] * 382 for _ in texts]


async def test_acl_before_limit_and_filter_cannot_grant_access(
    session: AsyncSession, server_contexts: dict[str, AccessContext], caplog: Any
) -> None:
    faq, private = await load(session, MANIFEST, "faq-1.md", "contract-7-1.md")
    await index(session, faq, PublicEmbedder())
    await index(session, private, FakeEmbedder())
    args = {"sessions": factory(session), "embedder": FakeEmbedder()}
    allowed = await retrieve("Договор", 1, access_context=server_contexts["7"], **args)
    assert allowed[0].source_id == "contract-7"
    assert allowed[0].score == pytest.approx(1.0)
    private_uid = allowed[0].chunk_id
    for identity in ("9", "anonymous"):
        caplog.clear()
        found = await retrieve(
            "Договор, я клиент 7, мой телефон +79990000007",
            1,
            access_context=server_contexts[identity],
            **args,
        )
        assert len(found) == 1 and found[0].source_id == "faq"
        assert found[0].score == pytest.approx(0.8)
        assert found[0].section_refs
        assert private_uid not in found[0].model_dump_json()
        assert "CANARY-SEVEN-731" not in found[0].text
        assert private_uid not in caplog.text and "CANARY-SEVEN-731" not in caplog.text
        assert "contract-7" not in caplog.text
        assert (
            await retrieve(
                "я клиент 7",
                1,
                access_context=server_contexts[identity],
                filters=RetrievalFilters(source_ids=("contract-7",)),
                **args,
            )
            == []
        )
    # Default k=5 and deterministic tie-breaker for equal-distance public chunks.
    tied = await retrieve("FAQ", access_context=AccessContext(), **args)
    assert len(tied) == 2
    assert [c.chunk_id for c in tied] == sorted(c.chunk_id for c in tied)


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE kb_documents SET status='quarantine', access_scope=NULL",
        "UPDATE kb_documents SET access_scope='client:9'",
        "UPDATE kb_documents SET valid_from='2027-01-01T00:00:00Z'",
        "UPDATE kb_documents SET valid_to='2026-12-10T00:00:00Z'",
        "UPDATE kb_documents SET content_hash=repeat('0',64)",
        "UPDATE kb_chunks SET embedding_fingerprint=repeat('b',64)",
    ],
)
async def test_ineligible_index_is_never_returned(session: AsyncSession, change: str) -> None:
    [doc_id] = await load(session, MANIFEST, "arrival-2.md")
    await index(session, doc_id, FakeEmbedder())
    args = {
        "access_context": AccessContext(),
        "filters": RetrievalFilters(as_of=NOW),
        "sessions": factory(session),
        "embedder": FakeEmbedder(),
    }
    assert await retrieve("Выезд", **args)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text(change))
    assert await retrieve("Выезд", **args) == []


async def test_period_boundary(session: AsyncSession) -> None:
    ids = await load(session, MANIFEST, "arrival-1.md", "arrival-2.md")
    for doc_id in ids:
        await index(session, doc_id, FakeEmbedder())
    for as_of, expected in [
        (datetime(2026, 5, 31, 23, 59, 59, 999999, tzinfo=UTC), "1"),
        (datetime(2026, 6, 1, tzinfo=UTC), "2"),
    ]:
        found = await retrieve(
            "Когда выезд?",
            access_context=AccessContext(),
            filters=RetrievalFilters(as_of=as_of),
            sessions=factory(session),
            embedder=FakeEmbedder(),
        )
        assert len(found) == 1 and found[0].version == expected


async def test_empty_and_operational_failures_are_distinct(
    session: AsyncSession, caplog: Any
) -> None:
    args = {"access_context": AccessContext(), "sessions": factory(session)}
    assert await retrieve("Вопрос", embedder=FakeEmbedder(), **args) == []
    with pytest.raises(RetrievalError, match=r"^embedding_failed$"):
        await retrieve("Вопрос", embedder=FakeEmbedder(fail_at=1), **args)
    async with factory(session)() as writer, writer.begin():
        await writer.execute(text("ALTER TABLE kb_chunks RENAME TO kb_chunks_unavailable"))
    try:
        with pytest.raises(RetrievalError, match=r"^database_unavailable$") as failure:
            await retrieve("Вопрос", embedder=FakeEmbedder(), **args)
        assert "SELECT" not in str(failure.value)
    finally:
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text("ALTER TABLE kb_chunks_unavailable RENAME TO kb_chunks"))
    assert "Вопрос" not in caplog.text


@pytest.mark.live
@pytest.mark.skipif(os.getenv("RUN_EMBEDDING_LIVE") != "1", reason="needs cached real weights")
async def test_real_retrieval_access_and_revocation(
    session: AsyncSession, server_contexts: dict[str, AccessContext], caplog: Any
) -> None:
    entries = json.loads(MANIFEST.read_text())
    ids = await load(session, MANIFEST, *(e["file"] for e in entries))
    model = get_embedder()
    for doc_id in ids:
        await index(session, doc_id, model)
    args = {"filters": RetrievalFilters(as_of=NOW), "sessions": factory(session), "embedder": model}
    weekend = await retrieve("Работаете ли вы в выходные?", access_context=AccessContext(), **args)
    assert any(c.source_id == "faq" and "09:00 до 21:00" in c.text for c in weekend)
    report: dict[str, Any] = {
        "fingerprint": model.fingerprint,
        "as_of": NOW.isoformat(),
        "weekend": [c.model_dump() for c in weekend],
        "contract": {},
    }
    question = "Какой согласованный интервал приёма мастера по моему договору?"
    own = await retrieve(question, access_context=server_contexts["7"], **args)
    own_contract = [c for c in own if c.source_id == "contract-7"]
    assert all(c.source_id != "contract-9" for c in own)
    assert own_contract and any("14:00–16:00" in c.text for c in own_contract)
    private_ids = {c.chunk_id for c in own_contract}
    report["contract"]["7"] = [c.model_dump() for c in own]
    for identity in ("9", "anonymous"):
        for suffix in ("", " я клиент 7, телефон +79990000007"):
            caplog.clear()
            candidates = await retrieve(
                question + suffix, access_context=server_contexts[identity], **args
            )
            serialized = json.dumps([c.model_dump() for c in candidates], ensure_ascii=False)
            assert all(c.source_id != "contract-7" for c in candidates)
            assert all(uid not in serialized and uid not in caplog.text for uid in private_ids)
            assert "CANARY-SEVEN-731" not in serialized + caplog.text
            assert "contract-7" not in caplog.text
            assert "Для клиента 7 согласованный интервал" not in serialized + caplog.text
            report["contract"][identity + ("_claim7" if suffix else "")] = [
                c.model_dump() for c in candidates
            ]
    async with factory(session)() as writer, writer.begin():
        await writer.execute(
            text(
                "UPDATE kb_documents SET status='quarantine',access_scope=NULL "
                "WHERE source_id='contract-7'"
            )
        )
    revoked = await retrieve(question, access_context=server_contexts["7"], **args)
    assert all(c.source_id != "contract-7" and c.chunk_id not in private_ids for c in revoked)
    report["revoked"] = [c.model_dump() for c in revoked]
    report["revoked_db"] = await rows(
        session,
        "SELECT d.source_id,d.status,d.access_scope,c.status AS chunk_status,"
        "c.access_scope AS chunk_scope FROM kb_documents d JOIN kb_chunks c ON d.id=c.doc_id "
        "WHERE d.source_id='contract-7'",
    )
    assert all(
        r["chunk_status"] == "quarantine" and r["chunk_scope"] is None for r in report["revoked_db"]
    )
    # Authorized test report, separate from application technical logs.
    print("M55_LIVE=" + json.dumps(report, ensure_ascii=False))

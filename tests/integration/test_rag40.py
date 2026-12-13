"""No paid requests. Exercise the evaluation boundary with the real SQL filters."""

from datetime import datetime

import pytest

from app import rag40
from app.services import retrieval
from app.services.answering import AnswerError, verify_candidates
from app.services.retrieval import AccessContext, RetrievalFilters, retrieve
from tests.integration.test_answering import ControlledClient
from tests.integration.test_indexing import MANIFEST, FakeEmbedder, index, load


async def test_historical_scope_and_ledger(session, monkeypatch):
    model = FakeEmbedder()
    for doc in await load(
        session, MANIFEST, "arrival-1.md", "arrival-2.md", "contract-7-1.md", "contract-9-1.md"
    ):
        await index(session, doc, model)
    monkeypatch.setattr(retrieval, "get_embedder", lambda: model)
    client = ControlledClient({"decision": "no_evidence", "evidence": []})
    monkeypatch.setattr(rag40, "get_llm_client", lambda: client)
    at = "2026-05-31T23:59:59Z"
    result = await rag40.predict(
        {"query": "выезд", "access_context": {"identity": "client:7"}, "as_of": at}
    )
    assert {(c["source_id"], c["version"]) for c in result["top"]} == {
        ("arrival", "1"),
        ("contract-7", "1"),
    }
    assert result["call"]["tokens_in"] == 100 and result["call"]["call_id"]
    assert result["answer"]["reason"] == "no_evidence"
    chunks = await retrieve(
        "выезд",
        access_context=AccessContext(7),
        filters=RetrievalFilters(as_of=datetime.fromisoformat(at)),
    )
    with pytest.raises(AnswerError, match="sources_unavailable"):
        await verify_candidates(
            session, chunks, access_context=AccessContext(9), as_of=datetime.fromisoformat(at)
        )
    with pytest.raises(ValueError, match="historical_effect"):
        await verify_candidates(
            session,
            chunks,
            access_context=AccessContext(7),
            lock=True,
            as_of=datetime.fromisoformat(at),
        )


def test_duplicate_ids_rejected(tmp_path, monkeypatch):
    rows = rag40.INPUT.read_text().splitlines()
    rows[-1] = rows[0]
    path = tmp_path / "rag.jsonl"
    path.write_text("\n".join(rows))
    monkeypatch.setattr(rag40, "INPUT", path)
    with pytest.raises(ValueError, match="invalid_case_ids"):
        rag40.inputs()


def test_resume_preserves_completed_cases_and_rejects_mixed_config(tmp_path, monkeypatch):
    monkeypatch.setattr(rag40, "OUTPUT", tmp_path / "predictions.json")
    config = {"model": "a"}
    data = rag40.resume(config)
    data["cases"]["RAG-01"] = {"run_id": "first"}
    rag40.save(data)
    assert rag40.resume(config) == data
    with pytest.raises(ValueError, match="incompatible_resume"):
        rag40.resume({"model": "b"})

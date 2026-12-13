"""Inspect both SQL branches and the actual reranking boundary before generation."""

import datetime as dt

import pytest
from sqlalchemy import text

from app.services import retrieval as r
from tests.integration.test_indexing import MANIFEST, FakeEmbedder, factory, index, load


def candidate(i):
    return r.Candidate(
        chunk_id=str(i),
        doc_id=i,
        source_id="faq",
        version="1",
        section=None,
        page=None,
        section_refs=[],
        text=str(i),
        score=0.1,
    )


def test_rrf_and_bounded_reranking():
    a, b, c = map(candidate, range(3))
    merged = r.fuse([b, a, c], [a, b])
    assert [x.chunk_id for x in merged] == ["0", "1", "2"]
    assert [x.score for x in merged] == pytest.approx([1 / 61 + 1 / 62, 1 / 61 + 1 / 62, 1 / 63])
    calls = []

    def score(pairs):
        calls.append(pairs)
        return list(range(len(pairs)))

    assert r.rerank("q", [], scorer=score) == []
    assert r.rerank("q", [a], scorer=score) == [a]
    ranked = r.rerank("q", list(map(candidate, range(15))), scorer=score)
    assert calls == [[("q", str(i)) for i in range(10)]]
    assert [x.chunk_id for x in ranked] == list("98765")
    with pytest.raises(r.RetrievalError, match="reranking_failed"):
        r.rerank("q", [a, b], scorer=lambda _: [float("nan"), 1])


async def test_branches_and_reranker_acl(session, monkeypatch, caplog):
    ids = await load(
        session,
        MANIFEST,
        "faq-1.md",
        "contract-7-1.md",
        "contract-9-1.md",
        "arrival-1.md",
        "arrival-2.md",
    )
    model = FakeEmbedder()
    for doc in ids:
        await index(session, doc, model)
    original = r.fuse
    stages = {}

    def capture(dense, lexical):
        stages["vector"] = dense
        stages["fts"] = lexical
        return original(dense, lexical)

    def score(pairs):
        stages["pairs"] = [t for _, t in pairs]
        return [0.0] * len(pairs)

    monkeypatch.setattr(r, "fuse", capture)
    monkeypatch.setattr(r, "get_scorer", lambda: score)
    args = {"sessions": factory(session), "embedder": model, "mode": "rerank"}
    boundary = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
    for identity, expected in [(7, 7), (9, 9), (None, None), (7, None)]:
        if identity == 7 and expected is None:
            async with factory(session)() as writer, writer.begin():
                await writer.execute(
                    text(
                        "UPDATE kb_documents SET status='quarantine', access_scope=NULL "
                        "WHERE source_id='contract-7'"
                    )
                )
        stages.clear()
        hits = await r.retrieve(
            "договор",
            access_context=r.AccessContext(identity),
            filters=r.RetrievalFilters(as_of=boundary),
            **args,
        )
        allowed = {f"contract-{expected}"} if expected else set()
        assert {c.source_id for c in stages["fts"]} == allowed
        for rows in [stages["vector"], hits]:
            assert {c.source_id for c in rows if c.source_id.startswith("contract-")} == allowed
        for n, marker in [(7, "CANARY-SEVEN-731"), (9, "CANARY-NINE-913")]:
            assert any(marker in t for t in stages["pairs"]) == (n == expected)
            assert marker not in caplog.text
        if expected != 7:
            assert not await r.retrieve(
                "я клиент 7, договор",
                access_context=r.AccessContext(identity),
                filters=r.RetrievalFilters(source_ids=("contract-7",)),
                **args,
            )
            assert stages["vector"] == stages["fts"] == []
    for when, v, hours in [
        (boundary - dt.timedelta(microseconds=1), "1", "48 часов"),
        (boundary, "2", "24 часов"),
    ]:
        stages.clear()
        await r.retrieve(
            "выезд",
            access_context=r.AccessContext(),
            filters=r.RetrievalFilters(as_of=when),
            **args,
        )
        for key in ["vector", "fts"]:
            assert {x.version for x in stages[key] if x.source_id == "arrival"} == {v}
        assert [hours in t for t in stages["pairs"] if "Плановый выезд" in t] == [True]

"""Explicit CPU experiment. Uses the intake_test-only migration/cleanup fixtures."""

import json
from importlib.metadata import version
from statistics import median
from time import perf_counter

from app.services.embeddings import get_embedder
from app.services.retrieval import (
    MODEL_ID,
    REVISION,
    AccessContext,
    RetrievalFilters,
    get_scorer,
    retrieve,
)
from tests.integration.test_indexing import MANIFEST, NOW, factory, index, load

CASES = [
    ("Можно обратиться в субботу?", ["faq@1"]),
    ("банковские карты", ["faq@1"]),
    ("Какой срок гарантии на выполненные работы?", ["warranty@1"]),
    ("Когда приедет мастер после подтверждения заявки?", ["arrival@2"]),
    ("Какой интервал приёма для учебной заявки X?", ["conflict-a@1", "conflict-b@1"]),
]
MODES = ["vector", "hybrid", "rerank"]
REPEATS = 5


def elapsed(start):
    return round(1000 * (perf_counter() - start), 2)


async def test_cpu_comparison(session):
    start = perf_counter()
    embedder = get_embedder()
    embedding_ms = elapsed(start)
    start = perf_counter()
    get_scorer()
    model_ms = elapsed(start)
    docs = await load(session, MANIFEST, *(x["file"] for x in json.loads(MANIFEST.read_text())))
    for doc in docs:
        await index(session, doc, embedder)
    args = {
        "access_context": AccessContext(),
        "filters": RetrievalFilters(as_of=NOW),
        "sessions": factory(session),
        "embedder": embedder,
    }
    warm = {}
    for mode in MODES:
        start = perf_counter()
        await retrieve(CASES[0][0], mode=mode, **args)
        warm[mode] = elapsed(start)
    results = {}
    for query, gold in CASES:
        row = {"gold": gold}
        results[query] = row
        for i in range(REPEATS):
            for mode in MODES[i % 3 :] + MODES[: i % 3]:
                start = perf_counter()
                hits = await retrieve(query, 5, mode=mode, **args)
                duration = elapsed(start)
                top = [f"{x.source_id}@{x.version}" for x in hits]
                assert len({x.chunk_id for x in hits}) == len(hits) == 5
                assert not any(x.startswith("contract-") for x in top)
                item = row.setdefault(
                    mode,
                    {
                        "top": top,
                        "ranks": [top.index(g) + 1 if g in top else None for g in gold],
                        "ms": [],
                    },
                )
                assert top == item["top"]
                item["ms"].append(duration)
    summary = {}
    for mode in MODES:
        ranks = [r[mode]["ranks"] for r in results.values()]
        summary[mode] = {
            "hit": [sum(any(x) for x in ranks), len(ranks)],
            "recall": [sum(bool(p) for x in ranks for p in x), sum(map(len, ranks))],
            "median_ms": median(t for r in results.values() for t in r[mode]["ms"]),
        }
    print(
        "M567="
        + json.dumps(
            {
                "model": MODEL_ID,
                "revision": REVISION,
                "library": version("sentence-transformers"),
                "embedding_revision": embedder.config.revision,
                "embedding_ms": embedding_ms,
                "model_ms": model_ms,
                "warm_ms": warm,
                "as_of": NOW.isoformat(),
                "scope": "anonymous",
                "documents": len(docs),
                "repeats": REPEATS,
                "summary": summary,
                "results": results,
            },
            ensure_ascii=False,
        )
    )

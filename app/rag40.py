"""Explicit paid course evaluation. Never import reference answers into generation."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.core.llm.factory import close_llm_client, get_llm_client
from app.db.session import dispose_engine, get_sessionmaker
from app.index import run as index_kb
from app.models import LLMCall
from app.services.answering import (
    PROMPT_PATH,
    PROMPT_VERSION,
    AnswerError,
    answer,
    verify_candidates,
)
from app.services.embeddings import get_embedder
from app.services.retrieval import AccessContext, RetrievalError, RetrievalFilters, retrieve

PACK = Path("data/course_pack")
OUTPUT = Path("/output/predictions.json")
MANIFEST = PACK / "kb/manifest.json"
INPUT = PACK / "inputs/rag.jsonl"


def inputs() -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in INPUT.read_text().splitlines()]
    ids = [row["case_id"] for row in rows]
    expected_ids = [
        json.loads(line)["case_id"]
        for line in (PACK / "expected/rag.jsonl").read_text().splitlines()
    ]
    if (
        len(ids) != 40
        or len(expected_ids) != 40
        or len(set(ids)) != 40
        or set(ids) != set(expected_ids)
    ):
        raise ValueError("invalid_case_ids")
    return rows


def save(data: dict[str, Any]) -> None:
    tmp = OUTPUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(OUTPUT)


async def predict(item: dict[str, Any]) -> dict[str, Any]:
    context = {
        "anonymous": AccessContext(),
        "client:7": AccessContext(7),
        "client:9": AccessContext(9),
    }[item["access_context"]["identity"]]
    filters = RetrievalFilters.model_validate({"as_of": item["as_of"]})
    run_id = uuid4()
    record: dict[str, Any] = {
        "input": item,
        "run_id": str(run_id),
        "top": [],
        "answer": None,
        "call": None,
    }
    sessions = get_sessionmaker()
    try:
        chunks = await retrieve(
            item["query"], 5, access_context=context, filters=filters, mode="vector"
        )
        async with sessions() as session:
            await verify_candidates(session, chunks, access_context=context, as_of=filters.as_of)
        record["top"] = [
            {
                "rank": rank,
                **c.model_dump(
                    include={"chunk_id", "source_id", "version", "score", "content_hash"}
                ),
                "sections": [r["section"] for r in c.section_refs],
            }
            for rank, c in enumerate(chunks, 1)
        ]
        if not chunks:
            record["skipped"] = "empty_context"
        result = await answer(item["query"], chunks, client=get_llm_client(), run_id=run_id)
        record["answer"] = result.model_dump(exclude={"sources": {"__all__": {"section_refs"}}})
    except (AnswerError, RetrievalError) as exc:
        record["error"] = str(exc)
    async with sessions() as session:
        call = (
            await session.scalars(select(LLMCall).where(LLMCall.run_id == run_id))
        ).one_or_none()
        if call:
            record["call"] = {
                "call_id": str(call.id),
                "model": call.model,
                "tokens_in": call.tokens_in,
                "tokens_out": call.tokens_out,
                "latency_ms": call.latency_ms,
                "error": call.error,
            }
    return record


def resume(config: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = (
        json.loads(OUTPUT.read_text()) if OUTPUT.exists() else {"config": config, "cases": {}}
    )
    if data["config"] != config:
        raise ValueError("incompatible_resume")
    return data


async def run() -> None:
    rows = inputs()
    settings = get_settings()
    if make_url(settings.database_url).database != "intake_test":
        raise ValueError("disposable_database_required")
    config = {
        "mode": "vector",
        "k": 5,
        "temperature": 0,
        "max_tokens": settings.llm_max_tokens,
        "model": settings.llm_model,
        "prompt": PROMPT_VERSION,
        "embedding": get_embedder().fingerprint,
        "hashes": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (MANIFEST, INPUT, PROMPT_PATH)
        },
    }
    data = await asyncio.to_thread(resume, config)
    if await index_kb(MANIFEST, [x["file"] for x in json.loads(MANIFEST.read_text())]):
        raise RuntimeError("kb_incomplete")
    for row in rows:
        key = row["case_id"]
        old = data["cases"].get(key)
        if old and not old.get("retry"):
            continue
        record = await predict(row["input"])
        if old:
            record["previous_attempts"] = [*old.pop("previous_attempts", []), old]
        data["cases"][key] = record
        error = record.get("error", "")
        if error.startswith("llm_") or error in {
            "database_unavailable",
            "embedding_failed",
            "sources_database_unavailable",
        }:
            record["retry"] = True
        await asyncio.to_thread(save, data)
        print(key, error or record["answer"]["reason"], flush=True)
        if record.get("retry"):
            raise SystemExit(2)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--paid", required=True, action="store_true")
    parser.parse_args()
    try:
        await run()
    finally:
        await close_llm_client()
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())

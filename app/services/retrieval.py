"""Authorized vector search, Russian FTS and reciprocal rank fusion."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, literal, select, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import get_sessionmaker
from app.models import KBChunk, KBDocument
from app.services.embeddings import Embedder, get_embedder, validate_vector
from app.services.indexing import available_chunks


@dataclass(frozen=True)
class AccessContext:
    """Application-owned identity. Never construct from query, contact or tool arguments.

    M1 API keys do not authenticate a client: HTTP/model callers must use anonymous
    until the application has a trusted client identity. Tests provide server fixtures.
    """

    client_id: int | None = None

    def __post_init__(self) -> None:
        if self.client_id is not None and (type(self.client_id) is not int or self.client_id <= 0):
            raise ValueError("invalid_trusted_client_id")

    @property
    def scope(self) -> str | None:
        return None if self.client_id is None else f"client:{self.client_id}"


class RetrievalFilters(BaseModel):
    """Allowlisted narrowing filters. Unknown keys (including scope/phone) are rejected."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    as_of: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    source_ids: tuple[str, ...] | None = None


class Candidate(BaseModel):
    model_config = ConfigDict(frozen=True)
    chunk_id: str  # stable M5.3 identity, not PostgreSQL sequence ID
    doc_id: int
    source_id: str
    version: str | None
    section: str | None
    page: int | None
    section_refs: list[dict[str, object]]
    text: str
    score: float  # cosine, FTS, RRF or cross-encoder score depending on stage
    # Optional for callers constructing legacy M5 candidates. SQL retrieval always
    # supplies both; effects require them to bind evidence to its indexed version.
    content_hash: str | None = None
    embedding_fingerprint: str | None = None


class RetrievalError(RuntimeError):
    """Safe operational failure code; an empty list is a successful empty search."""


Mode = Literal["vector", "hybrid", "rerank"]
MODEL_ID = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
REVISION = "1427fd652930e4ba29e8149678df786c240d8825"


class Scorer(Protocol):
    def __call__(self, pairs: list[tuple[str, str]]) -> list[float]: ...


@lru_cache(maxsize=1)
def get_scorer() -> Scorer:
    import torch
    from sentence_transformers import CrossEncoder

    torch.set_num_threads(2)
    model = CrossEncoder(MODEL_ID, revision=REVISION, device="cpu", trust_remote_code=False)

    def predict(pairs: list[tuple[str, str]]) -> list[float]:
        return [float(x) for x in model.predict(pairs, show_progress_bar=False)]

    return predict


def rerank(
    query: str, candidates: list[Candidate], *, scorer: Scorer | None = None
) -> list[Candidate]:
    batch = candidates[:10]
    if len(batch) < 2:
        return batch
    try:
        scores = (scorer or get_scorer())([(query, c.text) for c in batch])
        if len(scores) != len(batch) or not all(math.isfinite(x) for x in scores):
            raise ValueError("invalid_scores")
        ranked = [
            c.model_copy(update={"score": float(score)})
            for c, score in zip(batch, scores, strict=True)
        ]
        return sorted(ranked, key=lambda c: (-c.score, c.chunk_id))[:5]
    except Exception:
        raise RetrievalError("reranking_failed") from None


def fuse(vector: list[Candidate], lexical: list[Candidate]) -> list[Candidate]:
    items = {}
    scores: dict[str, float] = {}
    for branch in (vector, lexical):
        for rank, c in enumerate(branch, 1):
            items[c.chunk_id] = c
            scores[c.chunk_id] = scores.get(c.chunk_id, 0.0) + 1 / (60 + rank)
    return [
        items[uid].model_copy(update={"score": scores[uid]})
        for uid in sorted(items, key=lambda uid: (-scores[uid], uid))
    ]


async def hybrid_search(
    query: str, k: int, access_context: AccessContext, filters: RetrievalFilters | None = None
) -> list[Candidate]:
    return await retrieve(query, k, access_context=access_context, filters=filters, mode="hybrid")


async def retrieve(
    query: str,
    k: int = 5,
    *,
    access_context: AccessContext,
    filters: RetrievalFilters | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    embedder: Embedder | None = None,
    mode: Mode = "vector",
) -> list[Candidate]:
    """Return only authorized candidates, ordered by score DESC, then chunk_id ASC.

    No query, vectors, candidates or SQL exceptions are logged. Errors exposed to
    callers contain only a code; raw driver/model messages may contain private data.
    """
    if not isinstance(access_context, AccessContext):
        raise ValueError("trusted_access_context_required")
    if not query.strip() or "\x00" in query:
        raise ValueError("invalid_query")
    if type(k) is not int or not 1 <= k <= 100:
        raise ValueError("k_must_be_between_1_and_100")
    if mode not in ("vector", "hybrid", "rerank"):
        raise ValueError("unknown_search_mode")
    filters = filters or RetrievalFilters()
    try:
        if embedder is None:
            embedder = await asyncio.to_thread(get_embedder)
        batch = await asyncio.to_thread(embedder.encode, [query])
        if len(batch) != 1:
            raise ValueError("invalid_embedding_batch")
        vector = batch[0]
        validate_vector(vector)
    except Exception:
        raise RetrievalError("embedding_failed") from None

    allowed = available_chunks(
        as_of=filters.as_of,
        scope=access_context.scope,
        embedding_fingerprint=embedder.fingerprint,
    ).add_columns(KBDocument.source_id, KBDocument.version)
    if filters.source_ids is not None:
        allowed = allowed.where(KBDocument.source_id.in_(filters.source_ids))
    # Materialize the eligible set before ranking. This also avoids HNSW's
    # approximate scan returning fewer than k rows after selective ACL filtering.
    eligible = allowed.cte("eligible").prefix_with("MATERIALIZED")
    distance = eligible.c.embedding.cosine_distance(vector)
    depth = k if mode == "vector" else 10 if mode == "rerank" else max(k, 10)
    dense = (
        select(
            eligible.c.chunk_uid.label("uid"),
            (1 - distance).label("score"),
            literal("vector").label("branch"),
        )
        .order_by(distance, eligible.c.chunk_uid)
        .limit(depth)
    )
    hits = dense.subquery()
    if mode != "vector":
        # Push @@ into the base relation so PostgreSQL can use search_vector GIN.
        tsq = func.plainto_tsquery("russian", query)
        rank = func.ts_rank_cd(KBChunk.search_vector, tsq)
        lexical = (
            allowed.where(KBChunk.search_vector.op("@@")(tsq))
            .with_only_columns(
                KBChunk.chunk_uid.label("uid"),
                rank.label("score"),
                literal("fts").label("branch"),
                maintain_column_froms=True,
            )
            .order_by(rank.desc(), KBChunk.chunk_uid)
            .limit(depth)
        )
        hits = union_all(dense, lexical).subquery()
    # Both branches share one statement snapshot. Fetch text only for authorized hits.
    statement = (
        select(
            eligible.c.chunk_uid.label("chunk_id"),
            eligible.c.doc_id,
            eligible.c.source_id,
            eligible.c.version,
            eligible.c.section,
            eligible.c.page,
            eligible.c.section_refs,
            eligible.c.text,
            eligible.c.content_hash,
            eligible.c.embedding_fingerprint,
            hits.c.score,
            hits.c.branch,
        )
        .join_from(eligible, hits, eligible.c.chunk_uid == hits.c.uid)
        .order_by(hits.c.score.desc(), eligible.c.chunk_uid)
    )
    branches: dict[str, list[Candidate]] = {"vector": [], "fts": []}
    try:
        async with (sessions or get_sessionmaker())() as session:
            result = await session.execute(statement)
            for row in result.mappings():
                branches[row["branch"]].append(Candidate.model_validate(dict(row)))
    except SQLAlchemyError:
        raise RetrievalError("database_unavailable") from None
    if mode == "vector":
        return branches["vector"]
    merged = fuse(branches["vector"], branches["fts"])
    if mode == "rerank":
        return (await asyncio.to_thread(rerank, query, merged[:10]))[:k]
    return merged[:k]

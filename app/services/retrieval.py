"""M5.5: exact cosine top-k over SQL-authorized M5.4 vectors."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import get_sessionmaker
from app.models import KBDocument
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
    score: float  # cosine similarity = 1 - cosine distance; descending
    # Optional for callers constructing legacy M5 candidates. SQL retrieval always
    # supplies both; effects require them to bind evidence to its indexed version.
    content_hash: str | None = None
    embedding_fingerprint: str | None = None


class RetrievalError(RuntimeError):
    """Safe operational failure code; an empty list is a successful empty search."""


async def retrieve(
    query: str,
    k: int = 5,
    *,
    access_context: AccessContext,
    filters: RetrievalFilters | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    embedder: Embedder | None = None,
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
            (1 - distance).label("score"),
        )
        .order_by(distance, eligible.c.chunk_uid)
        .limit(k)
    )
    try:
        async with (sessions or get_sessionmaker())() as session:
            result = await session.execute(statement)
            return [Candidate.model_validate(dict(row)) for row in result.mappings()]
    except SQLAlchemyError:
        raise RetrievalError("database_unavailable") from None

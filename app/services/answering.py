"""M5.8 first pass: model selects evidence, application returns verified quotations."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.llm.base import LLMClient, LLMError, LLMResult
from app.core.llm.factory import get_llm_client
from app.models import KBChunk, KBDocument
from app.services.indexing import available_chunks
from app.services.llm_usage import record_llm_call
from app.services.retrieval import AccessContext, Candidate, RetrievalFilters, retrieve

PROMPT_VERSION = "rag_answer_v1"
PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / f"{PROMPT_VERSION}.md"


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunk_id: str
    quote: str = Field(min_length=1)


class EvidenceDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["supported", "no_evidence", "conflict"]
    evidence: list[Evidence]


class AnswerSource(BaseModel):
    chunk_id: str
    doc_id: int
    source_id: str
    version: str | None
    section: str | None
    section_refs: list[dict[str, object]]
    quote: str


class Answer(BaseModel):
    text: str
    sources: list[AnswerSource]
    found: bool
    reason: Literal["supported", "no_evidence", "conflict"]


class AnswerError(RuntimeError):
    """Operational/model-output failure, not a successful no-evidence decision."""


def quote_section(chunk: Candidate, quote: str) -> str | None:
    """Resolve every occurrence against spans in the unchanged final chunk text.

    Missing provenance, cross-section quotes and occurrences in different sections
    retain the chunk citation without claiming a particular section.
    """
    matched_ref: dict[str, object] | None = None
    start = chunk.text.find(quote)
    while start >= 0:
        end = start + len(quote)
        containing = []
        for ref in chunk.section_refs:
            left, right = ref.get("start_char"), ref.get("end_char")
            if not isinstance(left, int) or not isinstance(right, int):
                return None
            if not 0 <= left < right <= len(chunk.text):
                return None
            if left < end and start < right:
                if not left <= start < end <= right:
                    return None
                containing.append(ref)
        if len(containing) != 1:
            return None
        ref = containing[0]
        if matched_ref is not None and ref != matched_ref:
            return None
        matched_ref = ref
        # Include overlapping occurrences; never select the first match arbitrarily.
        start = chunk.text.find(quote, start + 1)
    section = matched_ref.get("section") if matched_ref else None
    return section if isinstance(section, str) else None


def validate_answer(decision: EvidenceDecision, chunks: list[Candidate]) -> Answer:
    by_id = {c.chunk_id: c for c in chunks}
    if len(by_id) != len(chunks):
        raise AnswerError("duplicate_context_id")
    sources = []
    seen = set()
    for evidence in decision.evidence:
        chunk = by_id.get(evidence.chunk_id)
        if chunk is None:
            raise AnswerError("unknown_citation")
        if not evidence.quote.strip() or evidence.quote not in chunk.text:
            raise AnswerError("unverified_quote")
        key = (evidence.chunk_id, evidence.quote)
        if key in seen:
            continue
        seen.add(key)
        sources.append(
            AnswerSource(
                chunk_id=chunk.chunk_id,
                doc_id=chunk.doc_id,
                source_id=chunk.source_id,
                version=chunk.version,
                section=quote_section(chunk, evidence.quote),
                section_refs=chunk.section_refs,
                quote=evidence.quote,
            )
        )
    if decision.decision == "no_evidence":
        if sources:
            raise AnswerError("invalid_no_evidence")
        return Answer(
            text="В доступных источниках нет подтверждённого ответа.",
            sources=[],
            found=False,
            reason="no_evidence",
        )
    if not sources:
        raise AnswerError("missing_evidence")
    if decision.decision == "conflict":
        if len({s.doc_id for s in sources}) < 2:
            raise AnswerError("missing_conflict_sources")
        return Answer(
            text="В источниках противоречивые условия. Требуется уточнение у оператора.",
            sources=sources,
            found=False,
            reason="conflict",
        )
    return Answer(
        text="\n\n".join(s.quote for s in sources), sources=sources, found=True, reason="supported"
    )


async def verify_candidates(
    session: AsyncSession,
    chunks: list[Candidate],
    *,
    access_context: AccessContext,
    lock: bool = False,
    as_of: datetime | None = None,
) -> None:
    """Reauthorize exact indexed snapshots without ranking or opening a transaction.

    Callers own the session/transaction. Effect callers take document locks first,
    matching the index publisher, then chunk locks in stable order. No external
    model or embedding calls belong in that transaction.
    """
    try:
        if lock and as_of is not None:
            raise ValueError("historical_effect_verification_forbidden")
        await _verify_candidates(
            session, chunks, access_context=access_context, lock=lock, as_of=as_of
        )
    except SQLAlchemyError:
        # Do not expose driver diagnostics or continue in the aborted transaction.
        # The caller's session context must unwind before handling this error.
        raise AnswerError("sources_database_unavailable") from None


async def _verify_candidates(
    session: AsyncSession,
    chunks: list[Candidate],
    *,
    access_context: AccessContext,
    lock: bool,
    as_of: datetime | None,
) -> None:
    if not isinstance(access_context, AccessContext):
        raise ValueError("trusted_access_context_required")
    if not chunks:
        return
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    if len(by_id) != len(chunks) or any(
        not chunk.content_hash or not chunk.embedding_fingerprint for chunk in chunks
    ):
        raise AnswerError("invalid_source_snapshot")
    if lock:
        await session.execute(
            select(KBDocument.id)
            .where(KBDocument.id.in_({chunk.doc_id for chunk in chunks}))
            .order_by(KBDocument.id)
            .with_for_update()
        )
        await session.execute(
            select(KBChunk.id)
            .where(KBChunk.chunk_uid.in_(by_id))
            .order_by(KBChunk.id)
            .with_for_update()
        )
    # Evaluate validity after acquiring locks, rather than at retrieval time.
    as_of = as_of or datetime.now(UTC)
    found: set[str] = set()
    fingerprints = {chunk.embedding_fingerprint for chunk in chunks}
    for fingerprint in sorted(value for value in fingerprints if value is not None):
        statement = (
            available_chunks(
                as_of=as_of,
                scope=access_context.scope,
                embedding_fingerprint=fingerprint,
            )
            .where(KBChunk.chunk_uid.in_(by_id))
            .add_columns(KBDocument.source_id, KBDocument.version)
            .execution_options(populate_existing=True)
        )
        for row, source_id, version in (await session.execute(statement)).all():
            previous = by_id.get(row.chunk_uid)
            if previous is None:
                raise AnswerError("sources_changed")
            current = Candidate(
                chunk_id=row.chunk_uid,
                doc_id=row.doc_id,
                source_id=source_id,
                version=version,
                section=row.section,
                page=row.page,
                section_refs=row.section_refs or [],
                text=row.text,
                score=previous.score,
                content_hash=row.content_hash,
                embedding_fingerprint=row.embedding_fingerprint,
            )
            if current != previous:
                raise AnswerError("sources_changed")
            found.add(previous.chunk_id)
    if found != set(by_id):
        raise AnswerError("sources_unavailable")


async def verify_answer_sources(
    session: AsyncSession,
    chunks: list[Candidate],
    sources: list[AnswerSource],
    *,
    access_context: AccessContext,
    lock: bool = False,
) -> None:
    """Validate stored citations and reauthorize only their concrete source rows."""
    checked = validate_answer(
        EvidenceDecision(
            decision="supported",
            evidence=[Evidence(chunk_id=source.chunk_id, quote=source.quote) for source in sources],
        ),
        chunks,
    )
    if checked.sources != sources:
        raise AnswerError("invalid_answer_sources")
    cited_ids = {source.chunk_id for source in sources}
    await verify_candidates(
        session,
        [chunk for chunk in chunks if chunk.chunk_id in cited_ids],
        access_context=access_context,
        lock=lock,
    )


async def answer(
    query: str,
    chunks: list[Candidate],
    *,
    client: LLMClient | None = None,
    request_id: str | None = None,
    run_id: UUID | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> Answer:
    """Internal API: chunks must be the current request's authorized retrieve result."""
    if not query.strip() or "\x00" in query:
        raise ValueError("invalid_query")
    if not chunks:
        return validate_answer(EvidenceDecision(decision="no_evidence", evidence=[]), chunks)
    client = client or get_llm_client()
    # No global candidate cache or conversation history; each call has fresh context.
    messages = [
        {"role": "system", "content": PROMPT_PATH.read_text()},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "question": query,
                    "chunks": [c.model_dump(exclude={"score"}) for c in chunks],
                },
                ensure_ascii=False,
            ),
        },
    ]
    call_id = uuid4()
    started = time.monotonic()
    result: LLMResult | None = None
    error: str | None = None
    attempted = True
    model = get_settings().llm_model or "unknown"
    try:
        result = await client.complete(
            messages,
            schema=EvidenceDecision,
            temperature=0,
            max_tokens=get_settings().llm_max_tokens,
            timeout=get_settings().llm_timeout,
        )
        decision = EvidenceDecision.model_validate(result.structured)
        return validate_answer(decision, chunks)
    except LLMError as exc:
        result, attempted = exc.result, exc.attempted
        model = exc.model or model
        error = exc.reason
        raise AnswerError("llm_" + exc.reason) from None
    except ValidationError:
        error = "invalid_output"
        raise AnswerError("invalid_output") from None
    except AnswerError as exc:
        error = str(exc)
        raise
    finally:
        if attempted:
            try:
                await record_llm_call(
                    request_id,
                    "rag_answer",
                    1,
                    call_id,
                    PROMPT_VERSION,
                    result,
                    error,
                    model=model,
                    latency_ms=round((time.monotonic() - started) * 1000),
                    sessions=sessions,
                    run_id=run_id,
                )
            except (SQLAlchemyError, ValueError):
                raise AnswerError("usage_record_failed") from None


async def ask(
    query: str,
    *,
    access_context: AccessContext,
    filters: RetrievalFilters | None = None,
    k: int = 5,
    client: LLMClient | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> Answer:
    chunks = await retrieve(
        query, k, access_context=access_context, filters=filters, sessions=sessions
    )
    return await answer(query, chunks, client=client, sessions=sessions)

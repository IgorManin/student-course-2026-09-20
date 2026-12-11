"""M5.4: stage vectors outside the transaction, then atomically replace one document."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime
from typing import Any, TypedDict

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import get_sessionmaker
from app.models import KBChunk, KBDocument
from app.services.chunking import ChunkingConfig, chunk_document, metadata_from_document
from app.services.embeddings import Embedder, get_embedder, validate_vector


class StoredChunk(TypedDict):
    uid: str | None
    signature: str | None
    model: str | None
    text: str
    vector: list[float] | None


class IndexingError(ValueError):
    pass


class IndexMetadata(BaseModel):
    """Expected snapshot of trusted M5.2 policy, never an alternative ACL authority."""

    model_config = ConfigDict(frozen=True)
    doc_id: int
    access_scope: str | None
    status: str
    valid_from: datetime | None
    valid_to: datetime | None

    @classmethod
    def from_document(cls, doc: KBDocument) -> IndexMetadata:
        return cls(
            doc_id=doc.id,
            access_scope=doc.access_scope,
            status=doc.status,
            valid_from=doc.valid_from,
            valid_to=doc.valid_to,
        )


def _state(doc: KBDocument) -> dict[str, Any]:
    return {col.name: getattr(doc, col.name) for col in KBDocument.__table__.columns}


def _signature(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


async def reindex_document(
    source_id: str,
    version: str | None,
    content_hash: str,
    metadata: IndexMetadata,
    *,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    embedder: Embedder | None = None,
    config: ChunkingConfig | None = None,
) -> dict[str, Any]:
    """Only a current M5.2 record may be indexed; ACL updates precede this operation.

    M5.2 writes (including failed-file revocations) synchronize existing chunk ACLs
    through a database trigger. Failed builds cannot undo these committed changes.
    """
    sessions = sessions or get_sessionmaker()
    config = config or ChunkingConfig()
    async with sessions() as session, session.begin():
        doc = await session.get(KBDocument, metadata.doc_id, with_for_update=True)
        if (
            doc is None
            or (doc.source_id, doc.version, doc.content_hash) != (source_id, version, content_hash)
            or IndexMetadata.from_document(doc) != metadata
        ):
            raise IndexingError("stale_or_missing_document")
        if any(s.get("quality_review_required") for s in doc.sections or []):
            raise IndexingError("ocr_quality_review_required")
        if doc.text is None:
            raise IndexingError("document_not_ingested")
        snapshot = _state(doc)
        chunks = chunk_document(doc.text, metadata_from_document(doc), config=config)
        stored = list(
            (
                await session.scalars(
                    select(KBChunk).where(KBChunk.doc_id == doc.id).order_by(KBChunk.id)
                )
            ).all()
        )
        # Every publication replaces rows with fresh sequence IDs. Capture this
        # generation under the same document lock used by publishers, including
        # the empty tuple for a document that has never been indexed.
        generation = tuple(row.id for row in stored)
        previous: list[StoredChunk] = [
            {
                "uid": row.chunk_uid,
                "signature": row.build_signature,
                "model": row.embedding_fingerprint,
                "text": row.text,
                "vector": None if row.embedding is None else list(row.embedding),
            }
            for row in stored
        ]
    if embedder is None:
        embedder = await asyncio.to_thread(get_embedder)
    signature = _signature(
        {
            "snapshot": snapshot,
            "chunks": [c.model_dump() for c in chunks],
            "embedding": embedder.fingerprint,
        }
    )
    if (
        len(previous) == len(chunks)
        and {r["uid"] for r in previous} == {c.id for c in chunks}
        and all(r["signature"] == signature and r["vector"] is not None for r in previous)
    ):
        return {"outcome": "unchanged", "doc_id": metadata.doc_id, "chunks": len(chunks)}
    # Reuse vectors only inside this document and this exact embedding space.
    reusable = {
        r["text"]: r["vector"]
        for r in previous
        if r["model"] == embedder.fingerprint and r["vector"] is not None
    }
    rows = []
    for chunk in chunks:
        vector = reusable.get(chunk.text)
        if vector is None:
            batch = await asyncio.to_thread(embedder.encode, [chunk.text])
            if len(batch) != 1:
                raise IndexingError("invalid_embedding_batch")
            vector = batch[0]
        validate_vector(vector)
        rows.append(
            KBChunk(
                doc_id=metadata.doc_id,
                chunk_index=chunk.chunk_index,
                text=chunk.text,
                section=chunk.section,
                page=chunk.page,
                chunk_uid=chunk.id,
                section_refs=[r.model_dump() for r in chunk.section_refs],
                access_scope=chunk.access_scope,
                status=chunk.status,
                content_hash=content_hash,
                embedding=vector,
                embedding_fingerprint=embedder.fingerprint,
                build_signature=signature,
                config_id=chunk.config_id,
            )
        )
    async with sessions() as session, session.begin():
        current = await session.get(KBDocument, metadata.doc_id, with_for_update=True)
        if current is None or _state(current) != snapshot:
            raise IndexingError("document_changed_during_build")
        current_generation = tuple(
            await session.scalars(
                select(KBChunk.id).where(KBChunk.doc_id == metadata.doc_id).order_by(KBChunk.id)
            )
        )
        if current_generation != generation:
            raise IndexingError("index_changed_during_build")
        await session.execute(delete(KBChunk).where(KBChunk.doc_id == metadata.doc_id))
        session.add_all(rows)
        await session.flush()
    return {
        "outcome": "indexed",
        "doc_id": metadata.doc_id,
        "chunks": len(rows),
        "embedding_fingerprint": embedder.fingerprint,
    }


def available_chunks(
    *, as_of: datetime, scope: str | None, embedding_fingerprint: str
) -> Select[KBChunk]:
    """Eligibility only, no ranking/search yet. Intervals are [valid_from, valid_to)."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise IndexingError("as_of_requires_timezone")
    allowed = ["all"] if scope is None else ["all", scope]
    return (
        select(KBChunk)
        .join(KBDocument)
        .where(
            KBDocument.status == "published",
            KBChunk.status == "published",
            KBDocument.access_scope.in_(allowed),
            KBChunk.access_scope == KBDocument.access_scope,
            KBDocument.valid_from.is_not(None),
            KBDocument.valid_from <= as_of,
            or_(KBDocument.valid_to.is_(None), KBDocument.valid_to > as_of),
            KBChunk.content_hash == KBDocument.content_hash,
            KBChunk.embedding_fingerprint == embedding_fingerprint,
            KBChunk.embedding.is_not(None),
            KBChunk.chunk_uid.is_not(None),
        )
    )


async def delete_source(
    source_id: str, *, sessions: async_sessionmaker[AsyncSession] | None = None
) -> None:
    sessions = sessions or get_sessionmaker()
    async with sessions() as session, session.begin():
        await session.execute(delete(KBDocument).where(KBDocument.source_id == source_id))

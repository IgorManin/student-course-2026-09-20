"""Документы M5.2 и схема будущих чанков. Векторы пока не создаются."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class KBDocument(Base):
    __tablename__ = "kb_documents"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_id: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    section: Mapped[str | None] = mapped_column(Text)
    access_scope: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="quarantine")
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applies_to: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str | None] = mapped_column(Text)
    sections: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB(none_as_null=True))
    manifest_source: Mapped[str | None] = mapped_column(Text)
    manifest_status: Mapped[str | None] = mapped_column(Text)
    ingestion_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("source_id", "version", name="uq_kb_documents_source_version"),
        Index(
            "ix_kb_documents_unknown_identity",
            "source_id",
            "filename",
            postgresql_where=sql_text("version IS NULL"),
        ),
        CheckConstraint(
            "status <> 'published' OR access_scope IS NOT NULL", name="published_scope"
        ),
    )


class KBChunk(Base):
    __tablename__ = "kb_chunks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    doc_id: Mapped[int] = mapped_column(
        ForeignKey("kb_documents.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    section: Mapped[str | None] = mapped_column(Text)
    page: Mapped[int | None] = mapped_column(Integer)
    # Источник, версия и scope доступны через doc_id; default-all отсутствует.

    __table_args__ = (
        UniqueConstraint("doc_id", "chunk_index", name="uq_kb_chunks_doc_index"),
        CheckConstraint("chunk_index >= 0", name="nonnegative_index"),
    )

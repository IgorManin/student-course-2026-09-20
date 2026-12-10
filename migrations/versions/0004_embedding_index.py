"""M5.4: measured 384-dimensional embeddings, FTS and immediate ACL synchronization.

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    for name in (
        "chunk_uid",
        "embedding_fingerprint",
        "build_signature",
        "config_id",
        "content_hash",
    ):
        op.add_column("kb_chunks", sa.Column(name, sa.String(64), nullable=True))
    op.add_column("kb_chunks", sa.Column("embedding", Vector(384), nullable=True))
    op.add_column("kb_chunks", sa.Column("access_scope", sa.Text(), nullable=True))
    op.add_column(
        "kb_chunks", sa.Column("status", sa.Text(), nullable=False, server_default="quarantine")
    )
    op.add_column(
        "kb_chunks", sa.Column("section_refs", postgresql.JSONB(none_as_null=True), nullable=True)
    )
    op.add_column(
        "kb_chunks",
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('russian'::regconfig, text)", persisted=True),
            nullable=True,
        ),
    )
    op.create_unique_constraint("uq_kb_chunks_uid", "kb_chunks", ["chunk_uid"])
    op.create_index(
        "ix_kb_chunks_embedding_hnsw",
        "kb_chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_index(
        "ix_kb_chunks_search_gin", "kb_chunks", ["search_vector"], postgresql_using="gin"
    )
    op.execute("""CREATE FUNCTION sync_kb_chunk_policy() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE kb_chunks SET access_scope=NEW.access_scope, status=NEW.status WHERE doc_id=NEW.id;
            RETURN NEW;
        END;
    $$""")
    op.execute("""CREATE TRIGGER kb_document_policy_update
        AFTER UPDATE OF access_scope, status ON kb_documents
        FOR EACH ROW EXECUTE FUNCTION sync_kb_chunk_policy()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER kb_document_policy_update ON kb_documents")
    op.execute("DROP FUNCTION sync_kb_chunk_policy()")
    op.drop_index("ix_kb_chunks_search_gin", table_name="kb_chunks")
    op.drop_index("ix_kb_chunks_embedding_hnsw", table_name="kb_chunks")
    op.drop_constraint("uq_kb_chunks_uid", "kb_chunks", type_="unique")
    for name in (
        "search_vector",
        "section_refs",
        "status",
        "access_scope",
        "embedding",
        "content_hash",
        "config_id",
        "build_signature",
        "embedding_fingerprint",
        "chunk_uid",
    ):
        op.drop_column("kb_chunks", name)
    # Do not drop a shared extension potentially used by other tables.

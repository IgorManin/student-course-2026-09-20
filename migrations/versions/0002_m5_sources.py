"""M5.1: справочники, пустая KB и nullable-поля валидации.

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _source_columns() -> list[sa.Column]:
    return [
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_row", sa.Integer(), nullable=False),
        sa.Column("source_hash", sa.String(64), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "clients",
        sa.Column("client_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("phone", sa.Text(), nullable=False),
        sa.Column("access_identity", sa.Text()),
        *_source_columns(),
    )
    op.create_index("ix_clients_phone", "clients", ["phone"], unique=False)
    op.create_table(
        "price",
        sa.Column("code", sa.Text(), primary_key=True),
        sa.Column("category", sa.Text()),
        sa.Column("name", sa.Text()),
        sa.Column("price", sa.Numeric(14, 2), nullable=False),
        sa.Column("unit", sa.Text()),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Text()),
        *_source_columns(),
        sa.CheckConstraint("price >= 0", name="nonnegative_price"),
        sa.CheckConstraint(
            "NOT active OR (name IS NOT NULL AND unit IS NOT NULL)", name="active_details"
        ),
    )
    op.create_table(
        "service_zones",
        sa.Column("district", sa.Text(), primary_key=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("version", sa.Text()),
        *_source_columns(),
    )
    op.create_table(
        "kb_documents",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("version", sa.Text()),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("section", sa.Text()),
        sa.Column("access_scope", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False, server_default="quarantine"),
        sa.Column("valid_from", sa.DateTime(timezone=True)),
        sa.Column("valid_to", sa.DateTime(timezone=True)),
        sa.Column("applies_to", sa.Text()),
        sa.UniqueConstraint("source_id", "version", name="uq_kb_documents_source_version"),
        sa.CheckConstraint(
            "status <> 'published' OR access_scope IS NOT NULL", name="published_scope"
        ),
    )
    op.create_table(
        "kb_chunks",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "doc_id",
            sa.BigInteger(),
            sa.ForeignKey("kb_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("section", sa.Text()),
        sa.Column("page", sa.Integer()),
        sa.UniqueConstraint("doc_id", "chunk_index", name="uq_kb_chunks_doc_index"),
        sa.CheckConstraint("chunk_index >= 0", name="nonnegative_index"),
    )
    op.add_column("requests", sa.Column("validation_outcome", sa.Text(), nullable=True))
    op.add_column("requests", sa.Column("validation_reason", sa.Text(), nullable=True))
    op.add_column(
        "requests",
        sa.Column("validation_sources", postgresql.JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    for column in ("validation_sources", "validation_reason", "validation_outcome"):
        op.drop_column("requests", column)
    for table in ("kb_chunks", "kb_documents", "service_zones", "price", "clients"):
        op.drop_table(table)

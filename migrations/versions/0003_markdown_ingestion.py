"""M5.2: текст и разделы документа без нарезки на чанки.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("kb_documents", sa.Column("text", sa.Text(), nullable=True))
    op.add_column(
        "kb_documents", sa.Column("sections", postgresql.JSONB(none_as_null=True), nullable=True)
    )
    for name in ("manifest_source", "manifest_status", "ingestion_reason"):
        op.add_column("kb_documents", sa.Column(name, sa.Text(), nullable=True))
    # Не удаляем допустимые в 0002 дубли: неоднозначность разбирает загрузчик.
    op.create_index(
        "ix_kb_documents_unknown_identity",
        "kb_documents",
        ["source_id", "filename"],
        unique=False,
        postgresql_where=sa.text("version IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_kb_documents_unknown_identity", table_name="kb_documents")
    for name in ("ingestion_reason", "manifest_status", "manifest_source", "sections", "text"):
        op.drop_column("kb_documents", name)

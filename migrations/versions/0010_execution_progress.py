"""Persist bounded read-loop progress independently of the graph checkpoint."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workflow_events", sa.Column("execution_progress", postgresql.JSONB(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("workflow_events", "execution_progress")

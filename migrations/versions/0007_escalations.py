"""M6 T02/T04: durable escalation per run; existing records are unchanged."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "escalations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.String(32), sa.ForeignKey("requests.id"), nullable=False),
        sa.Column("event_id", sa.Uuid(), sa.ForeignKey("workflow_events.id"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("state_schema_version", sa.Integer(), nullable=False),
        sa.Column("state_snapshot", JSONB(), nullable=False),
        sa.Column("operator_decision", sa.String()),
        sa.Column("operator_patch", JSONB()),
        sa.Column("operator_reason", sa.String()),
        sa.Column("decided_by", sa.String()),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("run_id", name="uq_escalations_run_id"),
    )
    op.create_index("ix_escalations_request_id", "escalations", ["request_id"])


def downgrade() -> None:
    op.drop_table("escalations")

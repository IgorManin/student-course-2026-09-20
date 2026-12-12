"""M6 first-event dialogue, run identity and local effect journal."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("requests", sa.Column("route_decision", sa.Text()))
    op.add_column("requests", sa.Column("route_reason", sa.Text()))
    op.add_column("llm_calls", sa.Column("run_id", sa.Uuid()))
    op.create_table(
        "workflow_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "request_id", sa.String(32), sa.ForeignKey("requests.id"), nullable=False, unique=True
        ),
        sa.Column("run_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("result", JSONB()),
    )
    op.create_table(
        "messages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.String(32), sa.ForeignKey("requests.id"), nullable=False),
        sa.Column("direction", sa.String(8), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("idem_key", sa.String(255), nullable=False, unique=True),
        sa.Column("text", sa.String(), nullable=False),
    )
    op.create_table(
        "tickets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "request_id", sa.String(32), sa.ForeignKey("requests.id"), nullable=False, unique=True
        ),
        sa.Column("fields", JSONB(), nullable=False),
        sa.Column("slot", sa.String()),
        sa.Column("master_id", sa.String()),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "actions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.String(32), sa.ForeignKey("requests.id"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("action_type", sa.String(32), nullable=False),
        sa.Column("logical_intent", sa.String(255), nullable=False),
        sa.Column("idem_key", sa.String(255), nullable=False, unique=True),
        sa.Column("args", JSONB(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("result", JSONB()),
        sa.Column("error", sa.String()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("request_id", "action_type", "logical_intent"),
    )


def downgrade() -> None:
    for table in ("actions", "tickets", "messages", "workflow_events"):
        op.drop_table(table)
    op.drop_column("llm_calls", "run_id")
    op.drop_column("requests", "route_reason")
    op.drop_column("requests", "route_decision")

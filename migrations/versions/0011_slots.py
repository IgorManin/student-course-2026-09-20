"""T17 local availability and database-enforced single occupancy."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slots",
        sa.Column("slot_id", sa.String(), primary_key=True),
        sa.Column("service_code", sa.String(), nullable=False),
        sa.Column("master_id", sa.String(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available", sa.Boolean(), nullable=False),
    )
    op.add_column(
        "workflow_events",
        sa.Column("related_ticket_id", sa.Uuid(), sa.ForeignKey("tickets.id"), nullable=True),
    )
    op.create_unique_constraint("uq_ticket_slot", "tickets", ["slot"])
    op.create_foreign_key("fk_ticket_slot", "tickets", "slots", ["slot"], ["slot_id"])


def downgrade() -> None:
    op.drop_column("workflow_events", "related_ticket_id")
    op.drop_constraint("fk_ticket_slot", "tickets", type_="foreignkey")
    op.drop_constraint("uq_ticket_slot", "tickets", type_="unique")
    op.drop_table("slots")

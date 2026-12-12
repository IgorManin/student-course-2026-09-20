"""M6.9: durable operator events and an idempotent decision receipt."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # T05 already stored escalated client notes without running the graph. Their
    # old result format had no marker; preserve recovery across these gaps.
    op.execute(
        "UPDATE workflow_events e SET result = e.result || jsonb_build_object('history_only', true) "
        "WHERE e.ordinal > 1 AND e.result->>'status'='escalated' "
        "AND NOT (e.result ? 'steps') AND e.result->'action_ids'='[]'::jsonb "
        "AND e.result->'call_ids'='[]'::jsonb "
        "AND EXISTS (SELECT 1 FROM escalations s JOIN workflow_events origin "
        "ON origin.id=s.event_id WHERE s.request_id=e.request_id AND origin.ordinal<e.ordinal) "
        "AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.run_id=e.run_id) "
        "AND NOT EXISTS (SELECT 1 FROM llm_calls l WHERE l.run_id=e.run_id)"
    )
    op.alter_column("workflow_events", "message_id", nullable=True)
    op.add_column(
        "workflow_events",
        sa.Column("event_type", sa.String(32), nullable=False, server_default="client_message"),
    )
    op.add_column("workflow_events", sa.Column("operator_input", postgresql.JSONB()))
    op.add_column("escalations", sa.Column("decision_event_id", sa.Uuid(), nullable=True))
    op.add_column("escalations", sa.Column("decision_fingerprint", sa.String(64), nullable=True))
    op.create_foreign_key(
        "fk_escalation_decision_event",
        "escalations",
        "workflow_events",
        ["decision_event_id"],
        ["id"],
    )
    op.create_unique_constraint(
        "uq_escalation_decision_event", "escalations", ["decision_event_id"]
    )
    op.create_check_constraint(
        "event_input_kind",
        "workflow_events",
        "(event_type='client_message' AND message_id IS NOT NULL AND operator_input IS NULL) OR "
        "(event_type='operator_decision' AND message_id IS NULL AND operator_input IS NOT NULL)",
    )


def downgrade() -> None:
    # Refuse to silently discard accepted decisions/audit history.
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM workflow_events WHERE event_type='operator_decision')"
        )
    ):
        raise RuntimeError("operator_events_prevent_lossy_downgrade")
    op.drop_constraint("event_input_kind", "workflow_events", type_="check")
    op.drop_constraint("uq_escalation_decision_event", "escalations", type_="unique")
    op.drop_constraint("fk_escalation_decision_event", "escalations", type_="foreignkey")
    op.drop_column("escalations", "decision_fingerprint")
    op.drop_column("escalations", "decision_event_id")
    op.drop_column("workflow_events", "operator_input")
    op.drop_column("workflow_events", "event_type")
    op.alter_column("workflow_events", "message_id", nullable=False)

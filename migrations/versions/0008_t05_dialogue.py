"""T05: ordered messages, per-message events and persistent clarification state."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # M1-M5 requests survived 0006 without workflow rows. Preserve their input
    # and idempotency key before moving deduplication to per-message events.
    op.execute(
        "INSERT INTO messages(id,request_id,direction,kind,idem_key,text) "
        "SELECT gen_random_uuid(),r.id,'in','client_message',concat(r.id,chr(58),'initial'),r.raw_text "
        "FROM requests r WHERE NOT EXISTS "
        "(SELECT 1 FROM messages m WHERE m.request_id=r.id AND m.direction='in')"
    )
    op.execute(
        "INSERT INTO workflow_events(id,request_id,run_id) "
        "SELECT gen_random_uuid(),r.id,gen_random_uuid() FROM requests r "
        "WHERE NOT EXISTS (SELECT 1 FROM workflow_events e WHERE e.request_id=r.id)"
    )
    op.execute(
        "UPDATE workflow_events e SET result=jsonb_build_object("
        "'request_id',r.id,'event_id',e.id,'run_id',e.run_id,'status',r.status,"
        "'route_decision',r.route_decision,'route_reason',r.route_reason,"
        "'action_ids','[]'::jsonb,'call_ids','[]'::jsonb) FROM requests r "
        "WHERE e.request_id=r.id AND e.result IS NULL "
        "AND r.status IN ('done','rejected','failed','escalated') "
        "AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.request_id=r.id)"
    )
    op.add_column(
        "requests", sa.Column("round_count", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column("requests", sa.Column("last_question_at", sa.DateTime(timezone=True)))
    op.add_column("messages", sa.Column("seq", sa.BigInteger(), sa.Identity(), nullable=False))
    op.add_column(
        "messages",
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    # Before T05 each request has one input and at most one output. Preserve this order.
    op.execute(
        "WITH ordered AS (SELECT id, row_number() OVER (ORDER BY request_id, direction='out', id) AS n FROM messages) UPDATE messages m SET seq=o.n FROM ordered o WHERE m.id=o.id"
    )
    op.execute(
        "SELECT setval(pg_get_serial_sequence('messages','seq'), COALESCE((SELECT max(seq) FROM messages), 0)+1, false)"
    )
    op.create_index("ix_messages_request_seq", "messages", ["request_id", "seq"], unique=True)
    op.add_column("workflow_events", sa.Column("message_id", sa.Uuid()))
    op.add_column("workflow_events", sa.Column("idem_key", sa.String(255)))
    op.add_column(
        "workflow_events", sa.Column("ordinal", sa.Integer(), nullable=False, server_default="1")
    )
    op.execute(
        "UPDATE workflow_events e SET message_id=m.id, idem_key=r.idem_key FROM requests r, messages m WHERE r.id=e.request_id AND m.request_id=r.id AND m.direction='in'"
    )
    op.alter_column("workflow_events", "message_id", nullable=False)
    op.alter_column("workflow_events", "idem_key", nullable=False)
    op.create_foreign_key(
        "fk_events_message", "workflow_events", "messages", ["message_id"], ["id"]
    )
    op.create_unique_constraint("uq_events_message", "workflow_events", ["message_id"])
    op.create_unique_constraint("uq_events_idem_key", "workflow_events", ["idem_key"])
    op.create_unique_constraint(
        "uq_events_request_ordinal", "workflow_events", ["request_id", "ordinal"]
    )
    op.drop_constraint("uq_workflow_events_request_id", "workflow_events", type_="unique")


def downgrade() -> None:
    # Refuse a lossy downgrade once a request has more than one event.
    op.create_unique_constraint("uq_workflow_events_request_id", "workflow_events", ["request_id"])
    for name in ("uq_events_request_ordinal", "uq_events_idem_key", "uq_events_message"):
        op.drop_constraint(name, "workflow_events", type_="unique")
    op.drop_constraint("fk_events_message", "workflow_events", type_="foreignkey")
    for name in ("ordinal", "idem_key", "message_id"):
        op.drop_column("workflow_events", name)
    op.drop_index("ix_messages_request_seq", table_name="messages")
    op.drop_column("messages", "created_at")
    op.drop_column("messages", "seq")
    op.drop_column("requests", "last_question_at")
    op.drop_column("requests", "round_count")

"""Durable events, ordered dialogue and local action journal for M6."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Event(Base):
    __tablename__ = "workflow_events"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"))
    message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id"), unique=True)
    idem_key: Mapped[str] = mapped_column(String(255), unique=True)
    event_type: Mapped[str] = mapped_column(String(32), server_default="client_message")
    related_ticket_id: Mapped[UUID | None] = mapped_column(ForeignKey("tickets.id"))
    operator_input: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    execution_progress: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ordinal: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    __table_args__ = (
        UniqueConstraint("request_id", "ordinal", name="uq_events_request_ordinal"),
        CheckConstraint(
            "(event_type='client_message' AND message_id IS NOT NULL "
            "AND operator_input IS NULL) OR "
            "(event_type='operator_decision' AND message_id IS NULL "
            "AND operator_input IS NOT NULL)",
            name="event_input_kind",
        ),
    )
    run_id: Mapped[UUID] = mapped_column(Uuid, default=uuid4, unique=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"))
    direction: Mapped[str] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(32))
    idem_key: Mapped[str] = mapped_column(String(255), unique=True)
    text: Mapped[str] = mapped_column(String)
    seq: Mapped[int] = mapped_column(BigInteger, Identity())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Action(Base):
    __tablename__ = "actions"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"))
    run_id: Mapped[UUID] = mapped_column(Uuid)
    action_type: Mapped[str] = mapped_column(String(32))
    logical_intent: Mapped[str] = mapped_column(String(255))
    idem_key: Mapped[str] = mapped_column(String(255), unique=True)
    args: Mapped[dict[str, Any]] = mapped_column(JSONB)
    fingerprint: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (UniqueConstraint("request_id", "action_type", "logical_intent"),)


class Ticket(Base):
    __tablename__ = "tickets"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), unique=True)
    fields: Mapped[dict[str, Any]] = mapped_column(JSONB)
    slot: Mapped[str | None] = mapped_column(String, ForeignKey("slots.slot_id"), unique=True)
    master_id: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String(16), default="created")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Escalation(Base):
    __tablename__ = "escalations"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    event_id: Mapped[UUID] = mapped_column(ForeignKey("workflow_events.id"))
    run_id: Mapped[UUID] = mapped_column(Uuid, unique=True)
    reason: Mapped[str] = mapped_column(String)
    state_schema_version: Mapped[int] = mapped_column(Integer)
    state_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    decision_event_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("workflow_events.id"), unique=True
    )
    decision_fingerprint: Mapped[str | None] = mapped_column(String(64))
    operator_decision: Mapped[str | None] = mapped_column(String)
    operator_patch: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    operator_reason: Mapped[str | None] = mapped_column(String)
    decided_by: Mapped[str | None] = mapped_column(String)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

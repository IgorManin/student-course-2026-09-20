"""M6.9 scoped cards and atomic decision/event reservation."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, text

from app.core.errors import Conflict, NotFound
from app.core.llm.base import LLMClient
from app.core.security import Operator
from app.db.session import get_sessionmaker
from app.models import Action, Escalation, Event, Message, Request, Ticket
from app.schemas.operator import EscalationCard, OperatorDecision
from app.services.actions import fingerprint
from app.services.retrieval import AccessContext
from app.services.t01_workflow import run_event, visible_workflow_result


async def get_escalation(escalation_id: UUID, operator: Operator) -> EscalationCard:
    async with get_sessionmaker()() as session, session.begin():
        escalation = await session.get(Escalation, escalation_id)
        if escalation is None:
            raise NotFound("escalation_not_found")
        operator.authorize(escalation.request_id)
        # Same request lock as mutations gives a coherent card/version snapshot.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": escalation.request_id},
        )
        await session.refresh(escalation)
        request = await session.get(Request, escalation.request_id)
        source = await session.get(Event, escalation.event_id)
        if request is None or source is None:
            raise Conflict("escalation_state_missing")
        events = list(
            await session.scalars(
                select(Event).where(Event.request_id == request.id).order_by(Event.ordinal)
            )
        )
        history = list(
            await session.scalars(
                select(Message).where(Message.request_id == request.id).order_by(Message.seq)
            )
        )
        actions = list(
            await session.scalars(
                select(Action)
                .where(Action.request_id == request.id)
                .order_by(Action.created_at, Action.id)
            )
        )
        if escalation.decision_event_id is not None:
            decided_event = await session.get(Event, escalation.decision_event_id)
            if decided_event is not None and decided_event.result is not None:
                source = decided_event
        state = await visible_workflow_result(
            source.result or {}, AccessContext(operator.kb_client_id)
        )
        allowed_state = {
            key: state[key]
            for key in (
                "classification",
                "facts",
                "facts_version",
                "existing_ticket_id",
                "checks",
                "missing",
                "trace",
                "validation_outcome",
                "validation_reason",
                "validation_sources",
                "required_action",
                "rag_answer",
                "result_redacted",
                "route_decision",
                "route_reason",
            )
            if key in state
        }
        return EscalationCard(
            id=escalation.id,
            request_id=request.id,
            version=events[-1].ordinal,
            state_schema_version=escalation.state_schema_version,
            status=request.status,
            reason=escalation.reason,
            decision=escalation.operator_decision,
            original_text=request.raw_text,
            state=allowed_state,
            history=[
                {
                    "id": str(m.id),
                    "direction": m.direction,
                    "kind": m.kind,
                    **({"text": m.text} if m.kind != "reply" else {}),
                }
                for m in history
            ],
            actions=[
                {
                    "action_id": str(a.id),
                    "run_id": str(a.run_id),
                    "type": a.action_type,
                    "status": a.status,
                    "result": {
                        k: v
                        for k, v in (a.result or {}).items()
                        if k in ("message_id", "ticket_id", "round_count")
                    },
                }
                for a in actions
            ],
        )


async def resolve_escalation(
    escalation_id: UUID,
    command: OperatorDecision,
    *,
    operator: Operator,
    client: LLMClient,
) -> dict[str, Any]:
    body = command.model_dump(mode="json", exclude_unset=True)
    body["patch"] = command.patch.model_dump(exclude_unset=True) if command.patch else None
    digest = fingerprint({**body, "actor": operator.subject})
    async with get_sessionmaker()() as session, session.begin():
        escalation = await session.get(Escalation, escalation_id)
        if escalation is None:
            raise NotFound("escalation_not_found")
        request_id = escalation.request_id
        operator.authorize(request_id)
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"), {"key": request_id}
        )
        await session.refresh(escalation, with_for_update=True)
        request = await session.get(Request, request_id, with_for_update=True)
        if request is None:
            raise Conflict("escalation_request_missing")
        if escalation.decision_event_id is not None:
            if escalation.decision_fingerprint != digest:
                raise Conflict("decision_already_applied")
            event_id = escalation.decision_event_id
        else:
            latest = await session.scalar(
                select(Event)
                .where(Event.request_id == request_id)
                .order_by(Event.ordinal.desc())
                .limit(1)
            )
            if (
                latest is None
                or latest.ordinal != command.expected_version
                or latest.result is None
                or request.status != "escalated"
            ):
                raise Conflict("stale_escalation_version")
            newest = await session.scalar(
                select(Escalation.id)
                .where(Escalation.request_id == request_id)
                .order_by(Escalation.created_at.desc())
                .limit(1)
            )
            if newest != escalation.id:
                raise Conflict("superseded_escalation")
            if command.decision == "edit" and await session.scalar(
                select(Ticket.id).where(Ticket.request_id == request_id)
            ):
                raise Conflict("completed_ticket_not_editable")
            source = await session.get(Event, escalation.event_id)
            if source is None or source.result is None:
                raise Conflict("escalation_state_missing")
            event = Event(
                id=uuid4(),
                run_id=uuid4(),
                request_id=request_id,
                message_id=None,
                event_type="operator_decision",
                idem_key=f"operator:{escalation.id}",
                ordinal=latest.ordinal + 1,
                operator_input={
                    **body,
                    "actor": operator.subject,
                    "source_event_id": str(source.id),
                    "escalation_id": str(escalation.id),
                    "history_changed": latest.ordinal != source.ordinal,
                },
            )
            session.add(event)
            await session.flush()
            event_id = event.id
            escalation.operator_decision = command.decision
            escalation.operator_patch = body["patch"]
            escalation.operator_reason = command.reason
            escalation.decided_by = operator.subject
            escalation.decided_at = datetime.now(UTC)
            escalation.decision_event_id = event.id
            escalation.decision_fingerprint = digest
            request.status = "in_progress"
    # The receipt is durable. Identical concurrent/recovery calls serialize in the graph.
    return await run_event(
        request_id,
        event_id=event_id,
        client=client,
        permissions=frozenset({"read_zone", "read_price", "create_ticket", "send_outbound"}),
        access_context=AccessContext(operator.kb_client_id),
    )

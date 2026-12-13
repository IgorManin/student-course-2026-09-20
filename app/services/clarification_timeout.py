"""T15 silence transition; the caller supplies the clock (no model or sleep)."""

from datetime import datetime, timedelta

from sqlalchemy import select, text

from app.db.session import get_sessionmaker
from app.models import Escalation, Event, Request
from app.services.workflow_routing import decide_route

# Course M3 test configuration; contracts §7 defines the inclusive boundary.
CLARIFY_SILENCE_TIMEOUT = timedelta(hours=24)


async def expire_clarification(request_id: str, *, now: datetime) -> bool:
    """Expire a persisted question once, serialized with intake and graph execution.

    Completed event results remain immutable for idempotent delivery. A pending
    new event wins over the old deadline and must be processed before expiration.
    """
    if now.tzinfo is None:
        raise ValueError("timezone_required")
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": request_id},
        )
        request = await session.get(Request, request_id, with_for_update=True)
        if (
            request is None
            or request.status != "need_info"
            or request.last_question_at is None
            or now < request.last_question_at + CLARIFY_SILENCE_TIMEOUT
        ):
            return False
        event = await session.scalar(
            select(Event).where(Event.request_id == request_id).order_by(Event.ordinal.desc())
        )
        if event is None or not event.result or event.result.get("status") != "need_info":
            return False
        state = event.result
        route = decide_route(
            state["classification"],
            state["checks"],
            missing=state.get("missing"),
            clarification_reasons=state.get("clarification_reasons"),
            silence_expired=True,
        )
        if route["route_reason"] != "молчание":
            return False
        request.status = "escalated"
        request.route_decision = route["route_decision"]
        request.route_reason = route["route_reason"]
        request.validation_outcome = route["validation_outcome"]
        request.validation_reason = route["validation_reason"]
        session.add(
            Escalation(
                request_id=request_id,
                event_id=event.id,
                run_id=event.run_id,
                reason="молчание",
                state_schema_version=state["state_schema_version"],
                state_snapshot={
                    **route,
                    "status": "escalated",
                    "request_id": request_id,
                    "event_id": str(event.id),
                    "run_id": str(event.run_id),
                },
            )
        )
        return True

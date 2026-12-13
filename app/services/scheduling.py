"""Code-owned slot selection and transactional booking, never an LLM tool."""

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Action, Event, Message, Request, Slot, Ticket
from app.services.actions import EvidenceCheck, fingerprint, reserve_action

_SLOT_CHOICE = re.compile(
    r"(?:^|(?<=[.!;\n]))\s*Выбираю слот (?P<slot>slot-[a-zA-Z0-9-]+)\s*(?=[.!;\n]|$)",
    re.IGNORECASE,
)
_TOMORROW = re.compile(r"(?:^|(?<=[.!;\n]))\s*(?P<time>Завтра)\s*(?=[.!;\n]|$)", re.IGNORECASE)


def slot_followup(text: str) -> bool:
    return bool(re.search(r"\bслот\w*\b", text, re.IGNORECASE))


def selected_slot(text: str) -> str | None:
    choices = list(_SLOT_CHOICE.finditer(text))
    return choices[0]["slot"] if len(choices) == 1 else None


def reschedule_requested(text: str) -> bool:
    return bool(
        re.fullmatch(r"Перенесите на слот slot-[a-zA-Z0-9-]+[.!]?", text.strip(), re.IGNORECASE)
    )


def slot_reply(text: str) -> str | None:
    match = _SLOT_CHOICE.fullmatch(text.strip().removesuffix(".").strip())
    return match["slot"] if match else None


def ground_time(preferred: str | None, text: str) -> tuple[str, str | None]:
    choices, wishes = list(_SLOT_CHOICE.finditer(text)), list(_TOMORROW.finditer(text))
    matches = choices + wishes
    if not matches and preferred is None:
        return text, None
    if len(matches) != 1:
        raise ValueError("time_not_grounded")
    match = matches[0]
    expected = match["slot"] if choices else match["time"]
    if preferred != expected:
        raise ValueError("time_not_grounded")
    # Preserve offsets of all other source evidence.
    start, end = match.span()
    return text[:start] + " " * (end - start) + text[end:], expected if choices else None


class SlotFixture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slot_id: str
    service_code: str
    master_id: str
    starts_at: datetime
    available: bool


SLOTS_FIXTURE = Path(__file__).resolve().parents[2] / "data/course_pack/reference/slots.json"


async def import_slots(session: AsyncSession) -> None:
    for value in json.loads(await asyncio.to_thread(SLOTS_FIXTURE.read_text)):
        row = SlotFixture.model_validate(value)
        await session.execute(insert(Slot).values(**row.model_dump()).on_conflict_do_nothing())


async def schedule_slot(
    ticket_id: UUID,
    slot: str,
    *,
    session: AsyncSession,
    request_id: str,
    run_id: UUID,
    message_id: UUID,
    permissions: frozenset[str],
    verify: EvidenceCheck,
) -> Action:
    """Caller commits booking and journal together; returned failed actions have no effect."""
    request = await session.get(Request, request_id, with_for_update=True)
    event = await session.scalar(
        select(Event).where(Event.run_id == run_id, Event.request_id == request_id)
    )
    message = await session.get(Message, message_id)
    ticket = await session.get(Ticket, ticket_id, with_for_update=True)
    if ticket is None or (
        ticket.request_id != request_id and (event is None or event.related_ticket_id != ticket.id)
    ):
        raise ValueError("ticket_not_found")
    if (
        request is None
        or request.status != "in_progress"
        or event is None
        or event.result is not None
        or message is None
        or message.request_id != request_id
        or message.direction != "in"
        or selected_slot(message.text) != slot
    ):
        raise ValueError("slot_choice_unconfirmed")
    args = {
        "ticket_id": str(ticket_id),
        "slot": slot,
        "facts_version": ticket.fields["facts_version"],
    }
    existing = await session.scalar(
        select(Action).where(Action.idem_key == f"{ticket_id}:schedule_slot").with_for_update()
    )
    if existing is not None:
        if existing.args != args or existing.fingerprint != fingerprint(args):
            raise ValueError(
                "slot_reschedule_requested" if existing.status == "done" else "action_conflict"
            )
        if existing.status == "done":
            if not existing.result:
                raise ValueError("missing_action_result")
            return existing
    action = await reserve_action(
        session,
        request_id=request_id,
        run_id=run_id,
        kind="schedule_slot",
        intent=str(ticket_id),
        args=args,
        idem_key=f"{ticket_id}:schedule_slot",
    )
    if action.status == "failed":
        return action
    if "schedule_slot" not in permissions:
        action.status, action.error = "failed", "action_denied"
        return action
    try:
        await verify(session)
    except ValueError as exc:
        action.status, action.error = "failed", str(exc)
        return action
    availability = await session.get(Slot, slot, with_for_update=True)
    occupied = await session.scalar(select(Ticket.id).where(Ticket.slot == slot))
    if ticket.slot:
        reason = "slot_reschedule_requested"
    elif availability is None:
        reason = "slot_unknown"
    elif availability.service_code != ticket.fields.get("service_code"):
        reason = "slot_service_mismatch"
    elif not availability.available or occupied:
        reason = "slot_unavailable"
    else:
        reason = None
    if reason or availability is None:
        action.status, action.error = "failed", reason or "slot_unknown"
        return action
    ticket.slot, ticket.master_id = slot, availability.master_id
    action.status = "done"
    action.result = {
        "ticket_id": str(ticket_id),
        "slot": slot,
        "master_id": availability.master_id,
        "starts_at": availability.starts_at.isoformat(),
        "message_id": str(message_id),
    }
    await session.flush()
    await verify(session)
    return action

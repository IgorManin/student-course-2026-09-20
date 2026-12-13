"""Per-message deduplication and trusted-dialogue correlation (M1 / T05).

Legacy inputs retain M1 keys. Authenticated adapters may provide a stable dialogue
namespace; each message then has its own Event and the open Request is reused.
Anonymous/contact-only inputs never implicitly continue another request.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict
from app.db.repositories.request_repo import RequestRepository
from app.models import Event, Message, Ticket
from app.models.request import Request
from app.schemas.request import RequestCreate
from app.services.scheduling import slot_followup


@dataclass(frozen=True)
class IntakeResult:
    request: Request
    is_new: bool
    event_id: UUID


def _normalize_text(value: str) -> str:
    return " ".join(value.split()).lower()


def build_thread_key(channel: str, client_contact: str | None) -> str:
    return f"{channel}:{client_contact or 'anon'}"


def build_idem_key(payload: RequestCreate) -> str:
    channel = payload.channel.value
    if payload.message_id:
        return f"{channel}:{payload.message_id}"

    # DECISION NEEDED — зафиксировать в docs/decisions.md.
    # ТЗ M1.7 задаёт дедуп "в окне TTL (сутки)", но UNIQUE-индекс на idem_key
    # не имеет TTL: без ограничителя легитимный повтор той же заявки на
    # следующий день упрётся в конфликт. Здесь ВРЕМЕННО добавлен date-bucket
    # по UTC-дате. Альтернативы:
    #   (a) date-bucket в ключе  — текущее, простое, но граница суток резкая;
    #   (b) отдельная таблица дедупа с TTL и фоновой очисткой;
    #   (c) TTL на стороне приложения (Redis) + не-unique idem_key.
    bucket = datetime.now(UTC).strftime("%Y-%m-%d")
    contact = payload.client_contact or "anon"
    raw = f"{channel}|{contact}|{_normalize_text(payload.raw_text)}|{bucket}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{channel}:hash:{digest}"


class IntakeService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = RequestRepository(session)

    async def _existing(self, idem_key: str) -> IntakeResult | None:
        event = await self._session.scalar(select(Event).where(Event.idem_key == idem_key))
        if event is None:
            return None
        request = await self._session.get(Request, event.request_id)
        if request is None:
            raise Conflict("event_request_missing")
        return IntakeResult(request, False, event.id)

    async def accept(
        self, payload: RequestCreate, *, trusted_thread: str | None = None
    ) -> IntakeResult:
        idem_key = build_idem_key(payload)
        if trusted_thread:
            if not payload.message_id:
                raise Conflict("conversation_requires_message_id")
            idem_key = (
                "dialogue:"
                + hashlib.sha256(f"{trusted_thread}:{payload.message_id}".encode()).hexdigest()
            )
            await self._session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": trusted_thread},
            )
        existing = await self._existing(idem_key)
        if existing:
            return existing
        thread_key = trusted_thread or build_thread_key(
            payload.channel.value, payload.client_contact
        )
        related_ticket_id = None
        if trusted_thread:
            candidates = list(
                await self._session.scalars(
                    select(Request).where(
                        Request.thread_key == thread_key,
                        Request.status.in_(["new", "in_progress", "need_info", "escalated"]),
                    )
                )
            )
            if len(candidates) > 1:
                raise Conflict("correlation_ambiguous")
            if candidates:
                request = candidates[0]
                # Same lock as the workflow, released at intake commit; never wait
                # for a model while holding a SQL transaction.
                await self._session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": request.id},
                )
                await self._session.refresh(request)
                if request.status in ("new", "in_progress", "need_info", "escalated"):
                    previous = (
                        await self._session.scalars(
                            select(Event)
                            .where(Event.request_id == request.id)
                            .order_by(Event.ordinal.desc())
                        )
                    ).first()
                    if previous is None or previous.result is None:
                        raise Conflict("previous_event_not_completed")
                    message = Message(
                        request_id=request.id,
                        direction="in",
                        kind="client_message",
                        idem_key=idem_key,
                        text=payload.raw_text,
                    )
                    self._session.add(message)
                    await self._session.flush()
                    event = Event(
                        request_id=request.id,
                        message_id=message.id,
                        idem_key=idem_key,
                        ordinal=previous.ordinal + 1,
                    )
                    self._session.add(event)
                    await self._session.flush()
                    if request.status == "escalated":
                        event.result = {
                            "request_id": request.id,
                            "event_id": str(event.id),
                            "run_id": str(event.run_id),
                            "status": "escalated",
                            "history_only": True,
                            "route_decision": "эскалация",
                            "route_reason": request.route_reason or "у_оператора",
                            "action_ids": [],
                            "call_ids": [],
                        }
                    else:
                        request.status = "in_progress"
                    return IntakeResult(request, False, event.id)
        if trusted_thread and slot_followup(payload.raw_text):
            # Terminal requests remain immutable (§10). The trusted channel may
            # link a new slot-only request to its one completed ticket.
            tickets = list(
                await self._session.scalars(
                    select(Ticket.id)
                    .join(Request, Ticket.request_id == Request.id)
                    .where(Request.thread_key == thread_key, Request.status == "done")
                )
            )
            if len(tickets) > 1:
                raise Conflict("correlation_ambiguous")
            related_ticket_id = tickets[0] if tickets else None
        try:
            created = await self._repo.create(
                channel=payload.channel.value,
                thread_key=thread_key,
                idem_key=idem_key,
                raw_text=payload.raw_text,
                client_contact=payload.client_contact,
                attachment_ref=payload.attachment_ref,
            )
        except IntegrityError:
            await self._session.rollback()
            racer = await self._existing(idem_key)
            if racer is None:
                raise
            return racer
        event = (
            await self._session.scalars(select(Event).where(Event.request_id == created.id))
        ).one()
        event.related_ticket_id = related_ticket_id
        await self._session.flush()
        return IntakeResult(created, True, event.id)

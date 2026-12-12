"""Регистрация ORM-моделей в ``Base.metadata`` (импортируется alembic env.py)."""

from __future__ import annotations

from app.models.knowledge import KBChunk, KBDocument
from app.models.llm_call import LLMCall
from app.models.reference import Client, Price, ServiceZone
from app.models.request import Request

__all__ = [
    "Action",
    "Client",
    "Escalation",
    "Event",
    "KBChunk",
    "KBDocument",
    "LLMCall",
    "Message",
    "Price",
    "Request",
    "ServiceZone",
    "Ticket",
]

from app.models.workflow import Action, Escalation, Event, Message, Ticket
